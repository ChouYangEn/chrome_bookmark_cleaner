"""/import — upload or paste bookmark exports."""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from ..db import get_db
from ..services.bookmark_import import ImportFormatError, insert_bookmarks, parse_bookmarks
from ..services import history

bp = Blueprint("importer", __name__)


@bp.get("/import")
def import_page():
    db = get_db()
    accounts = db.execute(
        "SELECT account, COUNT(*) n FROM bookmarks GROUP BY account ORDER BY account").fetchall()
    total = db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
    return render_template("import.html", accounts=accounts, total=total)


@bp.post("/import")
def import_submit():
    db = get_db()
    account = (request.form.get("account") or "").strip()
    sources = []
    for f in request.files.getlist("files"):
        if f and f.filename:
            sources.append((f.filename, f.read()))
    raw = (request.form.get("raw") or "").strip()
    if raw:
        sources.append(("貼上內容", raw))
    if not sources:
        flash("請選擇檔案或貼上書籤內容")
        return redirect(url_for("importer.import_page"))

    total_ins = total_skip = 0
    for name, content in sources:
        try:
            items = parse_bookmarks(content)
        except ImportFormatError as e:
            flash(f"{name}：{e}")
            continue
        ins, skip = insert_bookmarks(db, items, account)
        total_ins += ins
        total_skip += skip
        flash(f"{name}：解析 {len(items)} 筆，新增 {ins} 筆，重複略過 {skip} 筆")
    if len(sources) > 1:
        flash(f"合計新增 {total_ins} 筆，重複略過 {total_skip} 筆（帳號：{account or '(未指定)'}）")
    return redirect(url_for("table.index"))


@bp.post("/import/clear")
def clear_all():
    db = get_db()
    n = db.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
    with history.batch(db, "delete", "清空所有資料"):
        history.delete_all_bookmarks(db)
    db.commit()
    flash(f"已清空所有資料（刪除 {n} 筆書籤與其標籤）")
    return redirect(url_for("importer.import_page"))
