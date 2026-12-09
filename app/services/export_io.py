"""Export / re-import (回匯) helpers.

Export
------
* table export (CSV with BOM / XLSX / JSON) of the filtered bookmark table
* summary statistics (per-dimension counts, cross-tab, accounts, folders)
* tag-based Netscape bookmark HTML (folders built from chosen dimensions)
* full backup JSON  ``{"format": "bookmark-tagger-backup", "version": 1, ...}``
* LLM-friendly "待分類" files (JSONL / CSV) + prompt text

Re-import
---------
:func:`parse_upload` turns an uploaded file into either table rows or a backup
dict; :func:`run_reimport` matches rows to bookmarks, validates category
values against the schema and either returns a dry-run plan or applies it in
one transaction (``apply=True``).  :func:`restore_backup_replace` wipes the
database and restores a backup verbatim.
"""
from __future__ import annotations

import csv
import html
import io
import json
import re
from collections import Counter, OrderedDict
from datetime import datetime, timezone

from ..db import now_iso
from . import tags as tagsvc

BACKUP_FORMAT = "bookmark-tagger-backup"
TABLE_FORMAT = "bookmark-tagger-table"
UNTAGGED_LABEL = "(未標記)"
UNCLASSIFIED_FOLDER = "未分類"
MULTI_JOIN = " | "
SPLIT_RE = re.compile(r"\s*[|,、，;；]\s*")

FIXED_COLUMNS = ["id", "title", "url", "folder", "account", "added_at", "modified_at"]
FIELD_ALIASES = {
    "id": {"id", "編號", "bookmark_id"},
    "title": {"title", "名稱", "標題", "name"},
    "url": {"url", "網址", "href", "link", "連結"},
    "folder": {"folder", "資料夾"},
    "account": {"account", "帳號", "來源"},
    "added_at": {"added_at", "加入時間"},
    "modified_at": {"modified_at", "修改時間"},
    "page_summary": {"page_summary", "摘要", "網頁摘要"},
}
POLICIES = {"fill_empty": "只填入空白欄位",
            "keep_manual": "覆寫 AI 標籤，但保留手動標籤",
            "overwrite": "全部覆寫"}

try:  # optional dependency
    import openpyxl  # noqa: F401
    HAS_XLSX = True
except ImportError:  # pragma: no cover - depends on environment
    HAS_XLSX = False


class ReimportError(ValueError):
    pass


def _norm(s) -> str:
    return " ".join(str(s or "").replace("﻿", "").split()).casefold()


def _dims(schema):
    return schema.get("dimensions", [])


# ===================================================================== export
def fetch_records(db, p: dict) -> list[dict]:
    """All bookmarks matching table filter dict ``p`` (no pagination), with tags."""
    from ..blueprints.table import query_bookmarks
    q = dict(p, page=1, page_size=-1)   # LIMIT -1 = no limit in sqlite
    rows, _total = query_bookmarks(db, q)
    tags = tagsvc.get_tags(db, [r["id"] for r in rows])
    for r in rows:
        r["tags"] = tags.get(r["id"], {})
    return rows


def dim_header(dim: dict, style: str = "key") -> str:
    if style == "question":
        return f"{dim['question']} [{dim['key']}]"
    return dim["key"]


def table_rows(records, schema, header_style="key", meta=False, summary=False,
               as_lists=False) -> tuple[list[str], list[list]]:
    """Return ``(headers, rows)`` for the table export.

    Dimension cells are values joined with `` | `` (``as_lists`` keeps a list
    for multi dimensions, used by JSON export).
    """
    headers = list(FIXED_COLUMNS)
    dims = _dims(schema)
    for d in dims:
        headers.append(dim_header(d, header_style))
        if meta:
            headers += [f"{d['key']}_source", f"{d['key']}_confidence"]
    if summary:
        headers.append("page_summary")
    out = []
    for r in records:
        row = [r.get(c) if r.get(c) is not None else "" for c in FIXED_COLUMNS]
        for d in dims:
            t = r["tags"].get(d["key"])
            vals = t["values"] if t else []
            if as_lists and d.get("multi"):
                row.append(vals)
            else:
                row.append(MULTI_JOIN.join(vals))
            if meta:
                row += [t["source"] if t else "",
                        t["confidence"] if t and t["confidence"] is not None else ""]
        if summary:
            row.append(r.get("page_summary") or "")
        out.append(row)
    return headers, out


def to_csv(headers, rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(headers)
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def multi_csv(tables) -> bytes:
    """Several tables in one CSV, each preceded by its title, blank-line separated."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    for i, t in enumerate(tables):
        if i:
            w.writerow([])
        w.writerow([t["title"]])
        w.writerow(t["headers"])
        for r in t["rows"]:
            w.writerow(r)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _safe_sheet(name, used):
    name = re.sub(r"[\\/?*\[\]:]", "_", name)[:31] or "Sheet"
    base, n = name, 2
    while name in used:
        suffix = f"_{n}"
        name = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(name)
    return name


def _put(ws, row_idx, col_idx, value):
    c = ws.cell(row=row_idx, column=col_idx, value=value)
    if isinstance(value, str) and value.startswith("="):
        c.data_type = "s"   # never let a title become a formula
    return c


def to_xlsx(sheets, validations=None) -> bytes:
    """``sheets`` = [(name, headers, rows)].  ``validations`` (optional) =
    {sheet_name: [(col_index_1based, list_sheet, list_col_letter, n_items)]}."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    real_names = {}
    for name, headers, rows in sheets:
        sname = _safe_sheet(name, used)
        real_names[name] = sname
        ws = wb.create_sheet(sname)
        for j, h in enumerate(headers, 1):
            _put(ws, 1, j, h).font = Font(bold=True)
        for i, r in enumerate(rows, 2):
            for j, v in enumerate(r, 1):
                if isinstance(v, (list, tuple)):
                    v = MULTI_JOIN.join(map(str, v))
                _put(ws, i, j, "" if v is None else v)
        ws.freeze_panes = "A2"
    from openpyxl.utils import get_column_letter
    for sheet, specs in (validations or {}).items():
        ws = wb[real_names[sheet]]
        nrows = max(ws.max_row, 2)
        for col, list_sheet, list_col, n in specs:
            ref = f"'{real_names[list_sheet]}'!${list_col}$2:${list_col}${n + 1}"
            dv = DataValidation(type="list", formula1=ref, allow_blank=True,
                                showErrorMessage=False)
            letter = get_column_letter(col)
            dv.add(f"{letter}2:{letter}{max(nrows, 1000)}")
            ws.add_data_validation(dv)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def table_xlsx(headers, rows, schema, header_style) -> bytes:
    """Bookmark sheet + 分類清單 sheet with dropdowns on single-choice dim columns."""
    from openpyxl.utils import get_column_letter
    dims = _dims(schema)
    longest = max((len(d["categories"]) for d in dims), default=0)
    cat_headers = [d["key"] for d in dims]
    cat_rows = [[(d["categories"][i]["name"] if i < len(d["categories"]) else "")
                 for d in dims] for i in range(longest)]
    specs = []
    for j, d in enumerate(dims):
        if d.get("multi"):
            continue
        h = dim_header(d, header_style)
        if h in headers:
            specs.append((headers.index(h) + 1, "分類清單", get_column_letter(j + 1),
                          len(d["categories"])))
    return to_xlsx([("書籤", headers, rows), ("分類清單", cat_headers, cat_rows)],
                   validations={"書籤": specs})


def table_json(headers, rows, schema) -> dict:
    return {"format": TABLE_FORMAT, "version": 1, "exported_at": now_iso(),
            "dimensions": [d["key"] for d in _dims(schema)],
            "rows": [dict(zip(headers, r)) for r in rows]}


# -------------------------------------------------------------------- summary
def _cats_with_extras(dim, counter):
    names = [c["name"] for c in dim["categories"]]
    extras = sorted(k for k in counter if k not in names and k != UNTAGGED_LABEL)
    return names + extras


def _values(rec, key):
    t = rec["tags"].get(key)
    return t["values"] if t and t["values"] else [UNTAGGED_LABEL]


def _pct(n, total):
    return round(100.0 * n / total, 1) if total else 0.0


def summary_tables(records, schema, cross=None, folder_depth=1) -> list[dict]:
    """Return a list of ``{name, title, headers, rows}`` statistics tables."""
    total = len(records)
    tables = [{"name": "總覽", "title": "總覽", "headers": ["項目", "數值"],
               "rows": [["書籤總數", total], ["匯出時間", now_iso()]]}]
    for d in _dims(schema):
        cnt = Counter(v for r in records for v in _values(r, d["key"]))
        rows = [[name, cnt.get(name, 0), _pct(cnt.get(name, 0), total)]
                for name in _cats_with_extras(d, cnt)]
        rows.append([UNTAGGED_LABEL, cnt.get(UNTAGGED_LABEL, 0),
                     _pct(cnt.get(UNTAGGED_LABEL, 0), total)])
        title = f"{d['question']} [{d['key']}]" + ("（多選，百分比可能超過 100%）" if d.get("multi") else "")
        tables.append({"name": f"欄位-{d['key']}", "title": title,
                       "headers": ["分類", "數量", "百分比 (%)"], "rows": rows})
    dims = {d["key"]: d for d in _dims(schema)}
    if cross and cross[0] in dims and cross[1] in dims and cross[0] != cross[1]:
        a, b = dims[cross[0]], dims[cross[1]]
        pair = Counter()
        for r in records:
            for va in _values(r, a["key"]):
                for vb in _values(r, b["key"]):
                    pair[(va, vb)] += 1
        ca = Counter(k[0] for k in pair)
        cb = Counter(k[1] for k in pair)
        ra = _cats_with_extras(a, ca) + [UNTAGGED_LABEL]
        cbn = _cats_with_extras(b, cb) + [UNTAGGED_LABEL]
        rows = []
        for va in ra:
            line = [pair.get((va, vb), 0) for vb in cbn]
            rows.append([va] + line + [sum(line)])
        col_tot = [sum(pair.get((va, vb), 0) for va in ra) for vb in cbn]
        rows.append(["合計"] + col_tot + [sum(col_tot)])
        tables.append({"name": f"交叉-{a['key']}×{b['key']}",
                       "title": f"交叉表：{a['question']}（列） × {b['question']}（欄）",
                       "headers": [f"{a['key']} \\ {b['key']}"] + cbn + ["合計"],
                       "rows": rows})
    acc = Counter((r.get("account") or "(未指定)") for r in records)
    tables.append({"name": "帳號", "title": "各帳號書籤數",
                   "headers": ["帳號", "數量", "百分比 (%)"],
                   "rows": [[k, n, _pct(n, total)] for k, n in acc.most_common()]})
    depth = max(1, int(folder_depth or 1))
    fc = Counter("/".join((r.get("folder") or "").split("/")[:depth]) or "(無資料夾)"
                 for r in records)
    tables.append({"name": "資料夾", "title": f"各資料夾書籤數（前 {depth} 層）",
                   "headers": ["資料夾", "數量", "百分比 (%)"],
                   "rows": [[k, n, _pct(n, total)] for k, n in fc.most_common()]})
    return tables


# ---------------------------------------------------------- Netscape writing
def _unix(t):
    if not t:
        return None
    try:
        dt = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = int(dt.timestamp())
    return ts if ts > 0 else None


def netscape_html(nodes, root_name: str | None = None) -> str:
    """Render a Chrome/Firefox importable Netscape bookmark file.

    ``nodes`` = list of ``{"name": str, "children": [node], "links": [row]}``
    where ``row`` has ``url``, ``title``, ``added_at``, ``modified_at``.
    With ``root_name`` everything is wrapped in one top folder.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    esc = lambda s: html.escape(str(s or ""), quote=True)  # noqa: E731
    out = ["<!DOCTYPE NETSCAPE-Bookmark-file-1>",
           "<!-- This is an automatically generated file.",
           "     It will be read and overwritten.",
           "     DO NOT EDIT! -->",
           '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
           "<TITLE>Bookmarks</TITLE>", "<H1>Bookmarks</H1>", "<DL><p>"]

    def first_time(node):
        ts = [x for x in (_unix(r.get("added_at")) for r in node.get("links", [])) if x]
        ts += [x for x in (first_time(c) for c in node.get("children", [])) if x]
        return min(ts) if ts else None

    def link(r, ind):
        attrs = ""
        ad, md = _unix(r.get("added_at")), _unix(r.get("modified_at"))
        if ad:
            attrs += f' ADD_DATE="{ad}"'
        if md:
            attrs += f' LAST_MODIFIED="{md}"'
        out.append(f'{ind}<DT><A HREF="{esc(r["url"])}"{attrs}>'
                   f'{esc(r.get("title") or r["url"])}</A>')

    def folder(node, ind):
        ad = first_time(node) or now
        out.append(f'{ind}<DT><H3 ADD_DATE="{ad}" LAST_MODIFIED="{now}">{esc(node["name"])}</H3>')
        out.append(f"{ind}<DL><p>")
        for ch in node.get("children", []):
            folder(ch, ind + "    ")
        for r in node.get("links", []):
            link(r, ind + "    ")
        out.append(f"{ind}</DL><p>")

    if root_name:
        folder({"name": root_name, "children": nodes, "links": []}, "    ")
    else:
        for n in nodes:
            folder(n, "    ")
    out += ["</DL><p>", ""]
    return "\n".join(out)


def tag_tree(records, schema, dim_keys, keep_folder=False, multi_mode="first"):
    """Build folder nodes from dimensions in order; returns list of nodes."""
    dims = {d["key"]: d for d in _dims(schema)}
    dim_keys = [k for k in dim_keys if k in dims]
    root: dict = {"children": OrderedDict(), "links": []}

    def paths(rec):
        result = [[]]
        for k in dim_keys:
            t = rec["tags"].get(k)
            vals = (t["values"] if t and t["values"] else [UNCLASSIFIED_FOLDER])
            if multi_mode != "all":
                vals = vals[:1]
            result = [p + [v] for p in result for v in vals]
        if keep_folder:
            fparts = [x for x in (rec.get("folder") or "").split("/") if x]
            result = [p + fparts for p in result]
        return result

    for rec in records:
        for path in paths(rec):
            node = root
            for part in path:
                node = node["children"].setdefault(part, {"children": OrderedDict(), "links": []})
            node["links"].append(rec)

    def order_key(level, name):
        if level < len(dim_keys):
            names = [c["name"] for c in dims[dim_keys[level]]["categories"]]
            if name == UNCLASSIFIED_FOLDER and name not in names:
                return (2, 0, name)
            if name in names:
                return (0, names.index(name), name)
            return (1, 0, name)
        return (0, 0, name)

    def convert(node, level):
        kids = sorted(node["children"].items(), key=lambda kv: order_key(level, kv[0]))
        return [{"name": n, "children": convert(c, level + 1), "links": c["links"]}
                for n, c in kids]

    nodes = convert(root, 0)
    if root["links"]:   # no dims chosen and no folder → all at root level
        nodes.append({"name": UNCLASSIFIED_FOLDER, "children": [], "links": root["links"]})
    return nodes


# --------------------------------------------------------------------- backup
BOOKMARK_FIELDS = ["id", "url", "title", "folder", "account", "added_at", "modified_at",
                   "page_summary", "created_at"]


def make_backup(db, schema) -> dict:
    rows = [dict(r) for r in db.execute(
        f"SELECT {', '.join(BOOKMARK_FIELDS)} FROM bookmarks ORDER BY id")]
    tags = tagsvc.get_tags(db)
    for r in rows:
        r["tags"] = {k: {"value": (t["values"] if tagsvc.is_list_value(t["value"]) else t["value"]),
                         "source": t["source"], "confidence": t["confidence"],
                         "updated_at": t["updated_at"], "rule_id": t.get("rule_id"),
                         "locked": bool(t.get("locked"))}
                     for k, t in tags.get(r["id"], {}).items()}
    return {"format": BACKUP_FORMAT, "version": 1, "exported_at": now_iso(),
            "schema": schema, "bookmarks": rows}


def validate_backup(data) -> dict:
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT:
        raise ReimportError("不是 bookmark-tagger 完整備份檔")
    if not isinstance(data.get("bookmarks"), list):
        raise ReimportError("備份檔缺少 bookmarks 陣列")
    return data


def restore_backup_replace(db, data, *, commit=True) -> dict:
    """Wipe bookmarks + tags and restore the backup verbatim (ids kept)."""
    validate_backup(data)
    try:
        from . import history   # logged: the wiped bookmarks can be restored from 變更紀錄
        history.delete_all_bookmarks(db)
        nb = nt = 0
        for b in data["bookmarks"]:
            url = (b.get("url") or "").strip()
            if not url:
                continue
            cur = db.execute(
                "INSERT OR IGNORE INTO bookmarks(id, url, title, folder, account, added_at, "
                "modified_at, page_summary, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (b.get("id"), url, b.get("title"), b.get("folder"), b.get("account") or "",
                 b.get("added_at"), b.get("modified_at"), b.get("page_summary"),
                 b.get("created_at") or now_iso()))
            if not cur.rowcount:
                continue
            bid = cur.lastrowid if b.get("id") is None else b["id"]
            nb += 1
            for key, t in (b.get("tags") or {}).items():
                t = t if isinstance(t, dict) else {"value": t}
                stored = tagsvc.encode_value(t.get("value"))
                if stored is None:
                    continue
                src = t.get("source") or "manual"
                locked = t.get("locked")
                locked = (src == "manual") if locked is None else bool(locked)
                db.execute("INSERT INTO tags(bookmark_id, dim_key, value, source, confidence, "
                           "updated_at, rule_id, locked) VALUES (?,?,?,?,?,?,?,?)",
                           (bid, key, stored, src, t.get("confidence"),
                            t.get("updated_at") or now_iso(), t.get("rule_id"), int(locked)))
                nt += 1
        if commit:
            db.commit()
    except Exception:
        db.rollback()
        raise
    return {"bookmarks": nb, "tags": nt}


# ------------------------------------------------------------------------ LLM
def llm_rows(records, schema):
    keys = [d["key"] for d in _dims(schema)]
    headers = ["id", "title", "url", "folder"] + keys
    rows = [[r["id"], r.get("title") or "", r["url"], r.get("folder") or ""] + [""] * len(keys)
            for r in records]
    return headers, rows


def llm_jsonl(headers, rows) -> bytes:
    return "".join(json.dumps(dict(zip(headers, r)), ensure_ascii=False) + "\n"
                   for r in rows).encode("utf-8")


def llm_prompt(schema, fmt="jsonl") -> str:
    dims = _dims(schema)
    keys = [d["key"] for d in dims]
    lines = [
        "你是書籤分類助理。附件是一份「待分類」書籤清單"
        + ("（JSONL：每行一個 JSON 物件）" if fmt == "jsonl" else "（CSV，第一列為欄位名稱）") + "。",
        "每筆書籤有 id、title（名稱）、url（網址）、folder（原資料夾），以及下列空白的分類欄位："
        + "、".join(keys) + "。",
        "請依照每個欄位的問句與判斷準則，替每筆書籤填入分類。",
        "",
        "## 規則",
        "1. 只能使用下方列出的分類名稱，必須逐字完全相同（含空白與符號），不要自創分類、不要翻譯。",
        "2. 單選欄位只填一個分類；多選欄位可填多個，以「 | 」分隔。",
        "3. 不要修改 id、title、url、folder，也不要刪除或新增任何書籤。",
        "4. 無法判斷時，單選欄位請選最接近的分類（若有「其他」可選「其他」），不要留白。",
        "5. （可選）可為每個欄位加上 <欄位key>_confidence，填 0 到 1 的信心分數。",
        ("6. 輸出格式與輸入相同：每行一個 JSON 物件，不要加任何說明文字或 Markdown 程式碼框。"
         if fmt == "jsonl" else
         "6. 輸出格式與輸入相同：CSV，保留第一列欄位名稱，不要加任何說明文字或 Markdown 程式碼框。"),
        "",
        "## 分類欄位",
    ]
    for d in dims:
        lines.append("")
        lines.append(f"### {d['key']}（{'多選' if d.get('multi') else '單選'}）")
        lines.append(f"問句：{d['question']}")
        if d.get("description"):
            lines.append(f"整體準則：{d['description']}")
        lines.append("可用分類：")
        for c in d["categories"]:
            crit = f"：{c['criteria']}" if c.get("criteria") else ""
            lines.append(f"- {c['name']}{crit}")
    example = {"id": 1, "title": "範例", "url": "https://example.com/", "folder": "書籤列"}
    for d in dims:
        example[d["key"]] = d["categories"][0]["name"]
    lines += ["", "## 輸出範例（一筆）"]
    if fmt == "jsonl":
        lines.append(json.dumps(example, ensure_ascii=False))
    else:
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(list(example))
        w.writerow(list(example.values()))
        lines.append(buf.getvalue().rstrip("\n"))
    return "\n".join(lines) + "\n"


# ================================================================== re-import
def _decode_text(raw: bytes) -> str:
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _xlsx_rows(raw: bytes):
    if not HAS_XLSX:
        raise ReimportError("伺服器未安裝 openpyxl，無法讀取 XLSX；請改用 CSV（pip install openpyxl）")
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb["書籤"] if "書籤" in wb.sheetnames else wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    try:
        headers = [("" if h is None else str(h)) for h in next(it)]
    except StopIteration:
        return []
    rows = []
    for vals in it:
        if vals is None or all(v in (None, "") for v in vals):
            continue
        rows.append({h: v for h, v in zip(headers, vals) if h})
    wb.close()
    return rows


def parse_upload(filename: str, raw: bytes) -> dict:
    """Return ``{"kind": "table", "format", "rows": [dict]}`` or
    ``{"kind": "backup", "format": "backup", "backup": dict}``."""
    name = (filename or "").lower()
    if not raw:
        raise ReimportError("檔案是空的")
    if raw[:2] == b"PK" or name.endswith(".xlsx"):
        return {"kind": "table", "format": "xlsx", "rows": _xlsx_rows(raw)}
    text = _decode_text(raw)
    s = text.lstrip("﻿ \t\r\n")
    if s.startswith("{") or s.startswith("["):
        try:
            data = json.loads(s)
        except json.JSONDecodeError:
            data = None
            rows = []
            for i, line in enumerate(s.splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ReimportError(f"JSON/JSONL 解析失敗（第 {i} 行）：{e}") from e
                if isinstance(obj, dict):
                    rows.append(obj)
            return {"kind": "table", "format": "jsonl", "rows": rows}
        if isinstance(data, dict) and data.get("format") == BACKUP_FORMAT:
            return {"kind": "backup", "format": "backup", "backup": validate_backup(data)}
        if isinstance(data, dict) and isinstance(data.get("rows"), list):
            return {"kind": "table", "format": "json",
                    "rows": [r for r in data["rows"] if isinstance(r, dict)]}
        if isinstance(data, dict):
            return {"kind": "table", "format": "jsonl", "rows": [data]}
        if isinstance(data, list):
            return {"kind": "table", "format": "json",
                    "rows": [r for r in data if isinstance(r, dict)]}
        raise ReimportError("無法辨識的 JSON 結構")
    # CSV / TSV
    sample = s[:4096]
    first = sample.splitlines()[0] if sample else ""
    delim = max([",", "\t", ";"], key=first.count)
    reader = csv.DictReader(io.StringIO(s), delimiter=delim)
    rows = [{k: v for k, v in r.items() if k is not None} for r in reader
            if any((v or "").strip() for k, v in r.items() if k is not None and isinstance(v, str))]
    if not reader.fieldnames:
        raise ReimportError("無法辨識的檔案格式（需要 CSV / XLSX / JSON / JSONL）")
    return {"kind": "table", "format": "csv", "rows": rows}


# ------------------------------------------------------------ column mapping
_META_SUFFIX = re.compile(r"^(.*?)(?:[ _]+)(source|confidence|來源|信心)$", re.I)


def _resolve_dim(header, schema):
    h = _norm(header)
    if not h:
        return None
    for d in _dims(schema):
        if h == d["key"].casefold() or h == _norm(d["question"]):
            return d["key"]
    m = re.search(r"\[([a-z0-9_]+)\]\s*$", h)
    if m:
        for d in _dims(schema):
            if d["key"] == m.group(1):
                return d["key"]
    return None


def map_columns(headers, schema) -> dict:
    """Map header -> ("field", name) | ("dim", key) | ("source"/"confidence", key)."""
    mapping = {}
    for h in headers:
        if h is None:
            continue
        n = _norm(h)
        field = next((f for f, al in FIELD_ALIASES.items() if n in {a.casefold() for a in al}), None)
        if field:
            mapping[h] = ("field", field)
            continue
        key = _resolve_dim(h, schema)
        if key:
            mapping[h] = ("dim", key)
            continue
        m = _META_SUFFIX.match(str(h).strip())
        if m:
            key = _resolve_dim(m.group(1), schema)
            if key:
                kind = "source" if m.group(2).lower() in ("source", "來源") else "confidence"
                mapping[h] = (kind, key)
    return mapping


def rows_to_records(rows, schema):
    """Normalise table rows to records ``{line, fields..., tags: {key: {raw, source?, confidence?}}}``."""
    headers = []
    for r in rows:
        for h in r:
            if h not in headers:
                headers.append(h)
    mapping = map_columns(headers, schema)
    records = []
    for i, r in enumerate(rows, 2):
        rec = {"line": i, "tags": {}}
        for h, v in r.items():
            m = mapping.get(h)
            if not m:
                continue
            kind, name = m
            if kind == "field":
                rec[name] = v
            else:
                slot = rec["tags"].setdefault(name, {})
                slot["raw" if kind == "dim" else kind] = v
        records.append(rec)
    ignored = [h for h in headers if h not in mapping and h]
    dims_found = sorted({k for kind, k in mapping.values() if kind == "dim"})
    return records, {"columns": mapping, "ignored": ignored, "dims": dims_found}


def backup_to_records(data):
    records = []
    for i, b in enumerate(data["bookmarks"], 1):
        rec = {"line": i, "tags": {}}
        for f in ("id", "url", "title", "folder", "account", "added_at", "modified_at",
                  "page_summary"):
            rec[f] = b.get(f)
        for k, t in (b.get("tags") or {}).items():
            t = t if isinstance(t, dict) else {"value": t}
            rec["tags"][k] = {"raw": t.get("value"), "source": t.get("source"),
                              "confidence": t.get("confidence"), "from_backup": True}
        records.append(rec)
    return records


# ------------------------------------------------------------ value checking
def _compact(s):
    return re.sub(r"\s+", "", _norm(s))


def normalise_values(raw, dim) -> tuple[list[str], list[str]]:
    """Return (valid category names, unknown tokens) for a cell value."""
    if raw is None:
        return [], []
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw = str(raw)
    by_norm = {}
    for c in dim["categories"]:
        by_norm.setdefault(_norm(c["name"]), c["name"])
        by_norm.setdefault(_compact(c["name"]), c["name"])

    def lookup(tok):
        return by_norm.get(_norm(tok)) or by_norm.get(_compact(tok))

    if isinstance(raw, (list, tuple)):
        tokens = [str(t) for t in raw if t is not None and str(t).strip()]
    else:
        s = str(raw).strip()
        if not s:
            return [], []
        if s.startswith("[") and tagsvc.is_list_value(s):
            tokens = tagsvc.decode_value(s)
        elif lookup(s):
            tokens = [s]
        else:
            tokens = [t for t in SPLIT_RE.split(s) if t.strip()]
    valid, unknown = [], []
    for t in tokens:
        name = lookup(t)
        if name:
            if name not in valid:
                valid.append(name)
        else:
            unknown.append(str(t).strip())
    return valid, unknown


def _conf(v):
    if v in (None, ""):
        return None
    try:
        f = float(str(v).strip().rstrip("%"))
    except ValueError:
        return None
    if f > 1:
        f /= 100.0
    return max(0.0, min(1.0, f))


def _int_or_none(v):
    if v in (None, ""):
        return None
    try:
        return int(float(str(v).strip()))
    except ValueError:
        return None


def _s(v):
    return "" if v is None else str(v).strip()


# ---------------------------------------------------------------- the engine
def run_reimport(db, schema, records, opts, apply=False, info=None, commit=True) -> dict:
    """Match records, validate values, compute (and optionally apply) tag changes.

    opts: policy ('fill_empty'|'keep_manual'|'overwrite'), source ('manual'|'ai'),
    create_new (bool), clear_empty (bool).  Backup records keep their own
    source/confidence.
    """
    policy = opts.get("policy") if opts.get("policy") in POLICIES else "keep_manual"
    source = "ai" if opts.get("source") == "ai" else "manual"
    create_new = bool(opts.get("create_new"))
    clear_empty = bool(opts.get("clear_empty"))
    dims = {d["key"]: d for d in _dims(schema)}

    existing = {r["id"]: dict(r) for r in db.execute(
        "SELECT id, url, title, account FROM bookmarks")}
    by_url_acc = {(r["url"], r["account"] or ""): r["id"] for r in existing.values()}
    by_url: dict[str, list[int]] = {}
    for r in existing.values():
        by_url.setdefault(r["url"], []).append(r["id"])
    cur_tags = tagsvc.get_tags(db)

    stats = Counter()
    matched_by = Counter()
    unknown: dict = OrderedDict()
    unknown_dims = Counter()
    unmatched, ambiguous, changes, created = [], [], [], []
    updated_bids = set()
    pending_new = {}
    stats["rows"] = len(records)

    try:
        for rec in records:
            url = _s(rec.get("url"))
            rid = _int_or_none(rec.get("id"))
            has_acc = "account" in rec
            acc = _s(rec.get("account"))
            bid, how = None, None
            if rid is not None and rid in existing and (not url or existing[rid]["url"] == url):
                bid, how = rid, "id"
            elif url and has_acc and (url, acc) in by_url_acc:
                bid, how = by_url_acc[(url, acc)], "url_account"
            elif url and len(by_url.get(url, [])) == 1:
                bid, how = by_url[url][0], "url"
            elif url and len(by_url.get(url, [])) > 1:
                ambiguous.append({"line": rec["line"], "url": url, "title": _s(rec.get("title")),
                                  "count": len(by_url[url])})
                stats["ambiguous"] += 1
                continue
            label = _s(rec.get("title")) or url or f"id={rid}"
            is_new = False
            if bid is None:
                if not url:
                    stats["invalid"] += 1
                    unmatched.append({"line": rec["line"], "url": "", "title": label,
                                      "reason": "缺少網址且 id 不存在"})
                    continue
                if not create_new:
                    stats["unmatched"] += 1
                    unmatched.append({"line": rec["line"], "url": url, "title": label,
                                      "reason": "找不到對應書籤"})
                    continue
                key = (url, acc)
                is_new = True
                if key in pending_new:
                    bid = pending_new[key]
                else:
                    if apply:
                        cur = db.execute(
                            "INSERT INTO bookmarks(url, title, folder, account, added_at, "
                            "modified_at, page_summary, created_at) VALUES (?,?,?,?,?,?,?,?)",
                            (url, _s(rec.get("title")) or url, _s(rec.get("folder")), acc,
                             _s(rec.get("added_at")) or None, _s(rec.get("modified_at")) or None,
                             _s(rec.get("page_summary")) or None, now_iso()))
                        bid = cur.lastrowid
                    else:
                        bid = -(len(pending_new) + 1)
                    pending_new[key] = bid
                    created.append({"line": rec["line"], "url": url, "title": label,
                                    "account": acc})
                    stats["created"] += 1
                how = "new"
            else:
                matched_by[how] += 1
                stats["matched"] += 1
            label = (existing.get(bid) or {}).get("title") or label
            row_changed = False
            for key, cell in rec["tags"].items():
                dim = dims.get(key)
                if dim is None:
                    unknown_dims[key] += 1
                    continue
                valid, bad = normalise_values(cell.get("raw"), dim)
                for b in bad:
                    u = unknown.setdefault((key, b), {"dim": key, "value": b, "count": 0,
                                                      "examples": []})
                    u["count"] += 1
                    if len(u["examples"]) < 3:
                        u["examples"].append(f"第 {rec['line']} 列：{label}")
                    stats["unknown_values"] += 1
                if bad and not valid:
                    stats["cells_rejected"] += 1
                    continue
                if not dim.get("multi") and len(valid) > 1:
                    u = unknown.setdefault((key, " | ".join(valid)),
                                           {"dim": key, "value": " | ".join(valid),
                                            "count": 0, "examples": [],
                                            "reason": "單選欄位填了多個分類"})
                    u["count"] += 1
                    if len(u["examples"]) < 3:
                        u["examples"].append(f"第 {rec['line']} 列：{label}")
                    stats["cells_rejected"] += 1
                    continue
                old = (cur_tags.get(bid) or {}).get(key) if not is_new else None
                old_vals = old["values"] if old else []
                if cell.get("from_backup"):
                    src = cell.get("source") if cell.get("source") in ("ai", "manual", "rule", "default") \
                        else "manual"
                    conf = _conf(cell.get("confidence"))
                else:
                    src = source
                    conf = _conf(cell.get("confidence")) if source == "ai" else None
                if not valid:
                    if not (clear_empty and old):
                        continue
                    action = "clear"
                elif old_vals == valid or (set(old_vals) == set(valid) and dim.get("multi")):
                    stats["unchanged"] += 1
                    continue
                else:
                    action = "overwrite" if old else "add"
                if old:
                    if policy == "fill_empty" or (policy == "keep_manual"
                                                  and (old["source"] == "manual" or old.get("locked"))):
                        stats["skipped_policy"] += 1
                        continue
                stats[{"add": "tags_added", "overwrite": "tags_overwritten",
                       "clear": "tags_cleared"}[action]] += 1
                row_changed = True
                if len(changes) < 200:
                    changes.append({"line": rec["line"], "bookmark_id": bid if bid > 0 else None,
                                    "title": label, "dim": key, "question": dim["question"],
                                    "old": MULTI_JOIN.join(old_vals),
                                    "old_source": old["source"] if old else "",
                                    "new": MULTI_JOIN.join(valid), "source": src,
                                    "action": action})
                if apply:
                    if action == "clear":
                        tagsvc.clear_tag(db, bid, key, commit=False)
                    else:
                        value = valid if dim.get("multi") else valid[0]
                        tagsvc.set_tag(db, bid, key, value, source=src, confidence=conf,
                                       commit=False)
            if row_changed:
                updated_bids.add(bid)
        if apply and commit:
            db.commit()
    except Exception:
        if apply:
            db.rollback()
        raise

    stats["bookmarks_updated"] = len(updated_bids)
    stats["tag_changes"] = stats["tags_added"] + stats["tags_overwritten"] + stats["tags_cleared"]
    return {"stats": dict(stats), "matched_by": dict(matched_by),
            "unknown": list(unknown.values()), "unknown_dims": dict(unknown_dims),
            "unmatched": unmatched[:200], "ambiguous": ambiguous[:200],
            "created": created[:200], "changes": changes, "applied": apply,
            "options": {"policy": policy, "source": source, "create_new": create_new,
                        "clear_empty": clear_empty},
            "columns": info or {}}
