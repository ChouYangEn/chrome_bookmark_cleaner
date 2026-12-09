import io
from pathlib import Path

import pytest

from app.db import connect
from app.services.bookmark_import import (ImportFormatError, detect_format, insert_bookmarks,
                                          parse_bookmarks, parse_chrome_json,
                                          parse_netscape_html, unix_to_iso, webkit_to_iso)

FIX = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parent.parent


def test_netscape_folders_and_dates():
    items = parse_netscape_html((FIX / "chrome_export.html").read_text(encoding="utf-8"))
    by_url = {i["url"]: i for i in items}
    assert "javascript:alert(1)" not in by_url
    assert len(items) == 7
    py = by_url["https://docs.python.org/3/"]
    assert py["folder"] == "Bookmarks bar/Dev/Python"
    assert py["title"] == "Python 3 Docs"
    assert py["added_at"] == "2023-11-14T22:13:20+00:00"
    assert py["modified_at"] == "2023-11-14T23:13:20+00:00"
    assert by_url["https://flask.palletsprojects.com/"]["title"] == "Flask & friends"
    # folder after a nested folder closes, and after an empty folder
    assert by_url["https://github.com/"]["folder"] == "Bookmarks bar/Dev"
    assert by_url["https://mail.google.com/"]["folder"] == "Bookmarks bar"
    wiki = by_url["https://zh.wikipedia.org/wiki/貓"]
    assert wiki["folder"] == "Other bookmarks" and wiki["added_at"] is None
    assert by_url["ftp://ftp.example.com/pub/"]["title"] == "FTP site"
    assert by_url["https://notitle.example.com/"]["title"] == "https://notitle.example.com/"


def test_netscape_malformed_lowercase_unclosed():
    html = ('<dl><p><dt><h3>A</h3><dl><p><dt><a href="https://a.com" add_date="1700000000">a'
            '<dt><h3>B</h3><dl><dt><a href="https://b.com">b</a></dl>'
            '<dt><a href="https://c.com">c</a>')  # no closing </dl> for A / root
    items = parse_netscape_html(html)
    assert [(i["url"], i["title"], i["folder"]) for i in items] == [
        ("https://a.com", "a", "A"), ("https://b.com", "b", "A/B"), ("https://c.com", "c", "A")]
    assert items[0]["added_at"].startswith("2023-11-14")


def test_chrome_json():
    items = parse_chrome_json((FIX / "Bookmarks.json").read_text(encoding="utf-8"))
    by_url = {i["url"]: i for i in items}
    assert set(by_url) == {"https://huggingface.co/", "https://www.youtube.com/", "http://example.com/"}
    hf = by_url["https://huggingface.co/"]
    assert hf["folder"] == "書籤列/AI"
    assert hf["added_at"] == webkit_to_iso("13345000000000000")
    assert hf["modified_at"] is None
    assert by_url["https://www.youtube.com/"]["folder"] == "書籤列"
    assert by_url["https://www.youtube.com/"]["modified_at"] is not None
    assert by_url["http://example.com/"]["added_at"] is None
    assert by_url["http://example.com/"]["folder"] == "其他書籤"


def test_time_conversions():
    assert unix_to_iso("0") is None and unix_to_iso("") is None and unix_to_iso(None) is None
    assert unix_to_iso("1700000000") == "2023-11-14T22:13:20+00:00"
    assert unix_to_iso("1700000000000") == "2023-11-14T22:13:20+00:00"      # ms
    assert unix_to_iso("1700000000000000") == "2023-11-14T22:13:20+00:00"   # us
    # WebKit epoch: 11644473600 s between 1601 and 1970
    assert webkit_to_iso(str((1700000000 + 11644473600) * 10**6)) == "2023-11-14T22:13:20+00:00"
    assert webkit_to_iso("0") is None


def test_autodetect():
    assert detect_format((FIX / "Bookmarks.json").read_text(encoding="utf-8")) == "chrome_json"
    assert detect_format((FIX / "chrome_export.html").read_text(encoding="utf-8")) == "netscape_html"
    assert len(parse_bookmarks((FIX / "Bookmarks.json").read_bytes())) == 3
    assert len(parse_bookmarks(b"\xef\xbb\xbf" + (FIX / "chrome_export.html").read_bytes())) == 7
    with pytest.raises(ImportFormatError):
        parse_bookmarks("hello world")
    with pytest.raises(ImportFormatError):
        parse_bookmarks('{"no": "roots"}')
    with pytest.raises(ImportFormatError):
        parse_bookmarks('{broken json')


def test_sample_file_is_realistic():
    items = parse_bookmarks((ROOT / "data" / "sample_bookmarks.html").read_bytes())
    assert len(items) >= 30
    assert all(i["added_at"] for i in items)
    assert any(i["folder"].count("/") >= 2 for i in items)


def test_insert_dedup(app):
    db = connect(app.config["DATABASE"])
    items = parse_bookmarks((FIX / "chrome_export.html").read_bytes())
    assert insert_bookmarks(db, items, "a@gmail.com") == (7, 0)
    assert insert_bookmarks(db, items, "a@gmail.com") == (0, 7)
    assert insert_bookmarks(db, items, "b@gmail.com") == (7, 0)
    # None account is normalised so duplicates are still detected
    assert insert_bookmarks(db, items[:2], None) == (2, 0)
    assert insert_bookmarks(db, items[:2], "") == (0, 2)
    # missing times are filled from a later import
    db.execute("UPDATE bookmarks SET added_at=NULL WHERE url=?", (items[0]["url"],))
    db.commit()
    insert_bookmarks(db, items[:1], "a@gmail.com")
    row = db.execute("SELECT added_at FROM bookmarks WHERE url=? AND account='a@gmail.com'",
                     (items[0]["url"],)).fetchone()
    assert row[0] == items[0]["added_at"]
    db.close()


def test_import_page_upload_and_paste(client):
    assert client.get("/import").status_code == 200
    data = {"account": "me@gmail.com",
            "files": [(io.BytesIO((FIX / "chrome_export.html").read_bytes()), "bookmarks.html"),
                      (io.BytesIO((FIX / "Bookmarks.json").read_bytes()), "Bookmarks")]}
    r = client.post("/import", data=data, content_type="multipart/form-data", follow_redirects=True)
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "新增 7 筆" in body and "新增 3 筆" in body
    assert "Python 3 Docs" in body
    r = client.post("/import", data={"account": "me@gmail.com",
                                     "raw": (FIX / "chrome_export.html").read_text(encoding="utf-8")},
                    follow_redirects=True)
    assert "重複略過 7 筆" in r.get_data(as_text=True)
    r = client.post("/import", data={"raw": "garbage"}, follow_redirects=True)
    assert "無法辨識" in r.get_data(as_text=True)
    r = client.post("/import", data={}, follow_redirects=True)
    assert "請選擇檔案" in r.get_data(as_text=True)


def test_clear_all(client):
    client.post("/import", data={"raw": (FIX / "chrome_export.html").read_text(encoding="utf-8")})
    assert client.get("/api/table").get_json()["total"] == 7
    r = client.post("/import/clear", follow_redirects=True)
    assert "已清空" in r.get_data(as_text=True)
    assert client.get("/api/table").get_json()["total"] == 0
