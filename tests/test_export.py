"""Export / re-import (/export) and cluster bookmark-file export tests."""
import csv
import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from app.db import connect, now_iso
from app.services import clustering
from app.services import export_io as xio
from app.services.bookmark_import import parse_netscape_html

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _fresh_cache():
    clustering.clear_cache()
    yield
    clustering.clear_cache()


def insert(app, items, account="me"):
    """items: (title, url, folder, {dim: value | [values]} , source) -> ids"""
    conn = connect(app.config["DATABASE"])
    ids = []
    for it in items:
        title, url, folder, tags = it[:4]
        source = it[4] if len(it) > 4 else "ai"
        acc = it[5] if len(it) > 5 else account
        cur = conn.execute("INSERT INTO bookmarks(url, title, folder, account, added_at, created_at) "
                           "VALUES (?,?,?,?,?,?)",
                           (url, title, folder, acc, "2024-01-02T00:00:00+00:00", now_iso()))
        ids.append(cur.lastrowid)
        for dim, val in (tags or {}).items():
            if isinstance(val, list):
                val = json.dumps(val, ensure_ascii=False)
            conn.execute("INSERT INTO tags(bookmark_id, dim_key, value, source, confidence, updated_at)"
                         " VALUES (?,?,?,?,?,?)", (cur.lastrowid, dim, val, source, 0.9, now_iso()))
    conn.commit()
    conn.close()
    return ids


def tags_of(app, bid):
    conn = connect(app.config["DATABASE"])
    rows = {r["dim_key"]: dict(r) for r in conn.execute(
        "SELECT dim_key, value, source, confidence FROM tags WHERE bookmark_id=?", (bid,))}
    conn.close()
    return rows


SAMPLE = [
    ("Python Docs", "https://docs.python.org/", "Bar/Dev",
     {"topic": "程式開發", "content_type": "文件 / 參考"}, "ai"),
    ("Figma", "https://figma.com/", "Bar/Design",
     {"topic": "設計", "content_type": "工具 / 服務"}, "manual"),
    ("Some blog", "https://blog.example.com/", "Other", {"topic": "其他"}, "ai"),
    ("Untagged", "https://none.example.com/", "", {}, "ai"),
]


def read_csv(body: bytes):
    assert body.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))


def upload(client, content: bytes, filename, **form):
    data = {"file": (io.BytesIO(content), filename)}
    data.update(form)
    return client.post("/export/reimport", data=data, content_type="multipart/form-data")


def token_of(html):
    m = re.search(r'name="token" value="([0-9a-f]{32})"', html)
    assert m, html[:2000]
    return m.group(1)


def preview_and_confirm(client, content, filename, **form):
    r = upload(client, content, filename, **form)
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    tok = token_of(html)
    extra = {"confirm_schema": "1"} if form.get("restore_schema") else {}
    r2 = client.post("/export/reimport/confirm", data={"token": tok, **extra})
    assert r2.status_code == 200
    return html, r2.get_data(as_text=True)


# ------------------------------------------------------------------ page
def test_page_renders(app, client):
    insert(app, SAMPLE)
    r = client.get("/export?f_topic=程式開發")
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    for label in ["表格匯出", "完整備份", "給外部 AI 分類", "統計摘要", "回匯", "分群 → 書籤檔",
                  "全部分群匯出", 'name="f_topic" value="程式開發"']:
        assert label in html
    assert "<b>1</b> / 4" in html


# ------------------------------------------------------------- table export
def test_csv_export_bom_columns_and_filters(app, client):
    insert(app, SAMPLE)
    r = client.get("/export/table.csv?header=question&meta=1")
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    rows = read_csv(r.data)
    h = rows[0]
    assert h[:7] == ["id", "title", "url", "folder", "account", "added_at", "modified_at"]
    assert "這個書籤的主題領域是什麼？ [topic]" in h and "topic_source" in h
    assert len(rows) == 5
    figma = next(x for x in rows if x[1] == "Figma")
    assert figma[h.index("這個書籤的主題領域是什麼？ [topic]")] == "設計"
    assert figma[h.index("topic_source")] == "manual"
    # same filter params as the table
    rows = read_csv(client.get("/export/table.csv?f_topic=設計").data)
    assert len(rows) == 2 and rows[1][1] == "Figma" and rows[0][7] == "topic"
    rows = read_csv(client.get("/export/table.csv?f_topic=__none__&sort=title&dir=desc").data)
    assert [x[1] for x in rows[1:]] == ["Untagged"]


def test_json_export_multi_as_list(app, client):
    insert(app, SAMPLE)
    j = json.loads(client.get("/export/table.json").data)
    assert j["format"] == "bookmark-tagger-table" and len(j["rows"]) == 4
    assert j["rows"][0]["topic"] == "程式開發"


def test_csv_round_trip_policy(app, client):
    ids = insert(app, SAMPLE)
    rows = read_csv(client.get("/export/table.csv").data)
    h = rows[0]
    ti = h.index("topic")
    ci = h.index("content_type")
    for row in rows[1:]:
        if row[1] == "Python Docs":
            row[ti] = "ai / 機器學習"         # fuzzy: case-insensitive
        if row[1] == "Figma":
            row[ti] = "程式開發"               # manual tag -> kept by default policy
        if row[1] == "Untagged":
            row[ti] = " 設計 "
            row[ci] = "不存在的分類"
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    content = buf.getvalue().encode("utf-8-sig")

    html = upload(client, content, "edited.csv").get_data(as_text=True)
    assert "回匯預覽" in html and "不存在的分類" in html
    assert tags_of(app, ids[0])["topic"]["value"] == "程式開發"   # dry run: nothing written

    _, done = preview_and_confirm(client, content, "edited.csv")
    assert "回匯完成" in done
    t0 = tags_of(app, ids[0])
    assert t0["topic"]["value"] == "AI / 機器學習" and t0["topic"]["source"] == "manual"
    assert tags_of(app, ids[1])["topic"]["value"] == "設計"       # manual kept
    t3 = tags_of(app, ids[3])
    assert t3["topic"]["value"] == "設計" and "content_type" not in t3

    # overwrite everything
    preview_and_confirm(client, content, "edited.csv", policy="overwrite")
    assert tags_of(app, ids[1])["topic"]["value"] == "程式開發"


def test_fill_empty_policy_and_ai_source(app, client):
    ids = insert(app, SAMPLE)
    content = ("id,url,topic,topic_confidence\n"
               f"{ids[0]},https://docs.python.org/,設計,0.4\n"
               f"{ids[3]},https://none.example.com/,設計,80\n").encode()
    preview_and_confirm(client, content, "x.csv", policy="fill_empty", source="ai")
    assert tags_of(app, ids[0])["topic"]["value"] == "程式開發"
    t = tags_of(app, ids[3])["topic"]
    assert t["value"] == "設計" and t["source"] == "ai" and t["confidence"] == pytest.approx(0.8)


def test_xlsx_round_trip(app, client):
    pytest.importorskip("openpyxl")
    from openpyxl import load_workbook
    ids = insert(app, SAMPLE)
    r = client.get("/export/table.xlsx?header=question")
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames == ["書籤", "分類清單"]
    ws = wb["書籤"]
    headers = [c.value for c in ws[1]]
    col = headers.index("這個書籤的主題領域是什麼？ [topic]") + 1
    for row in range(2, ws.max_row + 1):
        if ws.cell(row=row, column=2).value == "Untagged":
            ws.cell(row=row, column=col, value="學習 / 知識")
    out = io.BytesIO()
    wb.save(out)
    preview_and_confirm(client, out.getvalue(), "edited.xlsx")
    assert tags_of(app, ids[3])["topic"]["value"] == "學習 / 知識"
    s = client.get("/export/summary.xlsx")
    assert s.status_code == 200
    wb = load_workbook(io.BytesIO(s.data))
    assert "欄位-topic" in wb.sheetnames and "帳號" in wb.sheetnames


# -------------------------------------------------------------- re-import
def test_unknown_values_reported_not_written(app, client):
    ids = insert(app, SAMPLE)
    content = (f"url,content_type,topic\nhttps://none.example.com/,亂填,設計、程式開發\n").encode()
    html = upload(client, content, "x.csv").get_data(as_text=True)
    assert "亂填" in html and "單選欄位填了多個分類" in html
    tok = token_of(html)
    client.post("/export/reimport/confirm", data={"token": tok})
    assert tags_of(app, ids[3]) == {}
    # token is single-use
    r = client.post("/export/reimport/confirm", data={"token": tok}, follow_redirects=True)
    assert "找不到暫存的上傳檔" in r.get_data(as_text=True)


def test_matching_rules(app, client):
    ids = insert(app, [("A", "https://same.example/", "", {}, "ai", "acc1"),
                       ("B", "https://same.example/", "", {}, "ai", "acc2"),
                       ("C", "https://uniq.example/", "", {}, "ai", "acc1")])
    schema = json.loads(Path(app.config["SCHEMA_PATH"]).read_text(encoding="utf-8"))
    conn = connect(app.config["DATABASE"])
    rows = [
        {"id": str(ids[0]), "url": "https://same.example/", "topic": "設計"},       # id+url
        {"id": str(ids[2]), "url": "https://same.example/", "account": "acc2",
         "topic": "其他"},                                                            # id/url mismatch -> url+account
        {"url": "https://uniq.example/", "topic": "程式開發"},                      # url unique
        {"url": "https://same.example/", "topic": "設計"},                          # ambiguous
        {"url": "https://new.example/", "title": "New", "topic": "設計"},           # unmatched
    ]
    records, info = xio.rows_to_records(rows, schema)
    plan = xio.run_reimport(conn, schema, records, {})
    assert plan["matched_by"] == {"id": 1, "url_account": 1, "url": 1}
    assert plan["stats"]["ambiguous"] == 1 and plan["stats"]["unmatched"] == 1
    plan = xio.run_reimport(conn, schema, records, {"create_new": True}, apply=True)
    assert plan["stats"]["created"] == 1
    assert tags_of(app, ids[1])["topic"]["value"] == "其他"
    assert tags_of(app, ids[2])["topic"]["value"] == "程式開發"
    new_id = conn.execute("SELECT id FROM bookmarks WHERE url='https://new.example/'").fetchone()[0]
    assert tags_of(app, new_id)["topic"]["value"] == "設計"
    conn.close()


def test_header_variants_and_multi_split(app):
    schema = {"version": 1, "dimensions": [
        {"key": "kind", "question": "類型？", "multi": True,
         "categories": [{"name": "文件"}, {"name": "工具"}, {"name": "AI / ML"}]}]}
    m = xio.map_columns(["類型？", "Foo [kind]", "kind_confidence", "網址", "zzz"], schema)
    assert m["類型？"] == ("dim", "kind") and m["Foo [kind]"] == ("dim", "kind")
    assert m["kind_confidence"] == ("confidence", "kind") and m["網址"] == ("field", "url")
    assert "zzz" not in m
    dim = schema["dimensions"][0]
    assert xio.normalise_values("文件, 工具", dim) == (["文件", "工具"], [])
    assert xio.normalise_values("ai/ml | 文件、xx", dim) == (["AI / ML", "文件"], ["xx"])
    assert xio.normalise_values(["工具"], dim) == (["工具"], [])


# --------------------------------------------------------------- summary
def test_summary_counts(app, client):
    insert(app, SAMPLE)
    insert(app, [("Other acc", "https://o.example/", "Bar/X", {"topic": "設計"}, "ai")],
           account="other")
    schema = json.loads(Path(app.config["SCHEMA_PATH"]).read_text(encoding="utf-8"))
    conn = connect(app.config["DATABASE"])
    from app.blueprints.table import parse_params
    recs = xio.fetch_records(conn, parse_params({}, schema))
    tables = {t["name"]: t for t in xio.summary_tables(recs, schema, ("topic", "content_type"))}
    topic = {r[0]: r[1:] for r in tables["欄位-topic"]["rows"]}
    assert topic["設計"] == [2, 40.0] and topic["程式開發"] == [1, 20.0]
    assert topic["(未標記)"] == [1, 20.0]
    cross = tables["交叉-topic×content_type"]
    hdr = cross["headers"]
    design = next(r for r in cross["rows"] if r[0] == "設計")
    assert design[hdr.index("工具 / 服務")] == 1 and design[hdr.index("(未標記)")] == 1
    assert cross["rows"][-1][0] == "合計" and cross["rows"][-1][-1] == 5
    assert dict((r[0], r[1]) for r in tables["帳號"]["rows"]) == {"me": 4, "other": 1}
    assert dict((r[0], r[1]) for r in tables["資料夾"]["rows"])["Bar"] == 3
    conn.close()
    body = client.get("/export/summary.csv?cx=topic&cy=intent").data
    assert body.startswith(b"\xef\xbb\xbf") and "交叉表".encode() in body
    html = client.get("/export").get_data(as_text=True)
    assert "40.0%" in html


# ------------------------------------------------------------- tag tree
def test_tag_tree_netscape(app, client):
    insert(app, SAMPLE)
    r = client.get("/export/tagtree.html?tree_dim=topic&tree_dim=content_type&root=R")
    body = r.get_data(as_text=True)
    assert body.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>")
    items = {i["url"]: i["folder"] for i in parse_netscape_html(body)}
    assert items == {
        "https://docs.python.org/": "R/程式開發/文件 / 參考",
        "https://figma.com/": "R/設計/工具 / 服務",
        "https://blog.example.com/": "R/其他/未分類",
        "https://none.example.com/": "R/未分類/未分類",
    }
    body = client.get("/export/tagtree.html?tree_dim=topic&tree_dim=&keep_folder=1&flat=1"
                      ).get_data(as_text=True)
    items = {i["url"]: i["folder"] for i in parse_netscape_html(body)}
    assert items["https://docs.python.org/"] == "程式開發/Bar/Dev"
    assert items["https://none.example.com/"] == "未分類"


# ---------------------------------------------------------------- backup
def _dump(app):
    conn = connect(app.config["DATABASE"])
    b = [tuple(r) for r in conn.execute("SELECT * FROM bookmarks ORDER BY id")]
    t = [tuple(r) for r in conn.execute("SELECT * FROM tags ORDER BY bookmark_id, dim_key")]
    conn.close()
    return b, t


def test_backup_wipe_restore(app, client):
    insert(app, SAMPLE)
    insert(app, [("Multi", "https://m.example/", "", {"topic": "設計"}, "manual")], account="x")
    before = _dump(app)
    raw = client.get("/export/backup.json").data
    data = json.loads(raw)
    assert data["format"] == "bookmark-tagger-backup" and data["version"] == 1
    assert data["schema"]["dimensions"] and len(data["bookmarks"]) == 5
    assert data["bookmarks"][0]["tags"]["topic"]["source"] == "ai"
    conn = connect(app.config["DATABASE"])
    conn.execute("DELETE FROM tags")
    conn.execute("DELETE FROM bookmarks")
    conn.commit()
    conn.close()
    assert _dump(app) == ([], [])
    preview, done = preview_and_confirm(client, raw, "backup.json", restore_mode="replace")
    assert "完整備份" in preview
    assert _dump(app) == before

    # merge mode with schema restore: change schema, then restore it from backup
    sp = Path(app.config["SCHEMA_PATH"])
    original = json.loads(sp.read_text(encoding="utf-8"))
    changed = dict(original, dimensions=original["dimensions"][:1])
    sp.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
    html = upload(client, raw, "backup.json", restore_schema="1").get_data(as_text=True)
    tok = token_of(html)
    # without the confirmation checkbox nothing happens
    r = client.post("/export/reimport/confirm", data={"token": tok})
    assert "確認以備份覆蓋標籤定義" in r.get_data(as_text=True)
    assert len(json.loads(sp.read_text(encoding="utf-8"))["dimensions"]) == 1
    client.post("/export/reimport/confirm", data={"token": tok, "confirm_schema": "1"})
    assert json.loads(sp.read_text(encoding="utf-8")) == original
    assert _dump(app)[0] == before[0]


# ------------------------------------------------------------------- LLM
def test_llm_export_and_prompt(app, client):
    ids = insert(app, SAMPLE)
    lines = client.get("/export/llm.jsonl?only_missing=1").get_data(as_text=True).splitlines()
    objs = [json.loads(x) for x in lines]
    assert len(objs) == 4   # every bookmark still misses "intent"
    assert all(o["topic"] == "" for o in objs) and set(objs[0]) >= {"id", "url", "intent"}
    rows = read_csv(client.get("/export/llm.csv").data)
    assert rows[0] == ["id", "title", "url", "folder", "topic", "content_type", "intent"]
    prompt = client.get("/export/llm_prompt.txt").get_data(as_text=True)
    assert "程式開發" in prompt and "content_type" in prompt and "逐字" in prompt
    # an AI fills it in and we bring it back as JSONL with source=ai
    filled = "\n".join(json.dumps(dict(o, intent="參考資料", intent_confidence=0.7),
                                  ensure_ascii=False) for o in objs)
    preview_and_confirm(client, filled.encode(), "done.jsonl", source="ai")
    t = tags_of(app, ids[3])["intent"]
    assert t["value"] == "參考資料" and t["source"] == "ai" and t["confidence"] == pytest.approx(0.7)


# ------------------------------------------------- cluster bookmark export
class _Tree(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.ok = True
        self.h3 = False
        self.folders = []

    def handle_starttag(self, tag, attrs):
        if tag == "dl":
            self.depth += 1
        elif tag == "h3":
            self.h3 = True
            assert "add_date" in dict(attrs)

    def handle_endtag(self, tag):
        if tag == "dl":
            self.depth -= 1
            self.ok = self.ok and self.depth >= 0
        elif tag == "h3":
            self.h3 = False

    def handle_data(self, data):
        if self.h3:
            self.folders.append(data)


def _cluster_data(app):
    items = []
    for i in range(50):
        items.append((f"Dev {i}", f"https://dev{i}.ex/?a=1&b=2", "Bar/Dev",
                      {"topic": "程式開發", "content_type": ["文件 / 參考", "工具 / 服務"][i % 2]}))
    for i in range(50):
        items.append((f"Des <{i}>", f"https://des{i}.ex/", "Bar/Des",
                      {"topic": "設計", "content_type": ["影片 / 課程", "程式碼庫"][i % 2]}))
    items.append(("none", "https://none.ex/", "", {}))
    insert(app, items)


def _check_structure(body):
    assert body.startswith("<!DOCTYPE NETSCAPE-Bookmark-file-1>")
    assert 'CONTENT="text/html; charset=UTF-8"' in body
    assert "<TITLE>Bookmarks</TITLE>" in body and "<H1>Bookmarks</H1>" in body
    assert body.count("<DL><p>") == body.count("</DL><p>")
    t = _Tree()
    t.feed(body)
    assert t.ok and t.depth == 0
    return t


def test_cluster_export_all_and_subset(app, client):
    _cluster_data(app)
    folders = client.get("/api/clusters?k=2").get_json()["folders"]
    names = {f["id"]: f for f in folders}
    assert set(names) == {"c0", "c1", "unc"} and names["c0"]["children"]

    r = client.get("/clusters/export.html?k=2")
    assert re.search(r'filename="bookmarks_clusters_\d{8}\.html"', r.headers["Content-Disposition"])
    body = r.get_data(as_text=True)
    _check_structure(body)
    items = parse_netscape_html(body)
    assert len(items) == 101
    root = items[0]["folder"].split("/")[0]
    assert re.fullmatch(r"分群書籤 \d{4}-\d{2}-\d{2}", root)
    assert any(i["folder"] == f"{root}/未分類" for i in items)
    assert "https://dev0.ex/?a=1&b=2" in {i["url"] for i in items}
    assert 'ADD_DATE="' in body and "Des &lt;0&gt;" in body

    # top-level selection: includes its sub-folders; no 未分類 by default
    c0 = names["c0"]
    body = client.get(f"/clusters/export.html?k=2&sel=c0&root=X").get_data(as_text=True)
    _check_structure(body)
    paths = {i["folder"] for i in parse_netscape_html(body)}
    assert paths == {f"X/{c0['name']}/{ch['name']}" for ch in c0["children"]}

    # sub-folder only, under its parent's name; plus 未分類 explicitly; flat
    sub = names["c1"]["children"][0]
    body = client.get(f"/clusters/export.html?k=2&sel={sub['id']}&inc_unclassified=1&flat=1"
                      ).get_data(as_text=True)
    _check_structure(body)
    items = parse_netscape_html(body)
    paths = {i["folder"] for i in items}
    assert paths == {f"{names['c1']['name']}/{sub['name']}", "未分類"}
    assert len(items) == sub["count"] + 1

    # all folders but without 未分類
    items = parse_netscape_html(client.get("/clusters/export.html?k=2&inc_unclassified=0"
                                           ).get_data(as_text=True))
    assert len(items) == 100
