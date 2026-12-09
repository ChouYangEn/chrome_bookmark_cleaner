import json

import pytest

from app.db import connect
from app.services import tags as T


@pytest.fixture
def db(app):
    conn = connect(app.config["DATABASE"])
    for i in (1, 2, 3, 4):
        conn.execute("INSERT INTO bookmarks(id,url,title,folder,account,created_at) "
                     "VALUES (?,?,?,?,?,?)", (i, f"https://e{i}.com/", f"t{i}", "", "", "x"))
    conn.commit()
    yield conn
    conn.close()


def test_set_get_and_clear(db):
    T.set_tag(db, 1, "topic", "設計", source="ai", confidence=0.8)
    T.set_tag(db, 2, "topic", "程式開發")
    tags = T.get_tags(db)
    assert tags[1]["topic"] == {"value": "設計", "values": ["設計"], "source": "ai",
                                "confidence": 0.8, "updated_at": tags[1]["topic"]["updated_at"],
                                "rule_id": None, "locked": False}
    assert tags[2]["topic"]["source"] == "manual"
    assert set(T.get_tags(db, [2])) == {2}
    assert T.get_tags(db, []) == {}
    # overwrite
    T.set_tag(db, 1, "topic", "其他", source="manual")
    assert T.get_tags(db, [1])[1]["topic"]["value"] == "其他"
    assert T.get_tags(db, [1])[1]["topic"]["confidence"] is None
    assert T.clear_tag(db, 1, "topic") == 1
    assert 1 not in T.get_tags(db)
    # None value clears
    T.set_tag(db, 2, "topic", None)
    assert T.get_tags(db) == {}


def test_list_values(db):
    T.set_tag(db, 1, "tags", ["A", "B", "A", ""])
    t = T.get_tags(db)[1]["tags"]
    assert json.loads(t["value"]) == ["A", "B"]
    assert t["values"] == ["A", "B"]
    T.set_tag(db, 2, "tags", [])
    assert 2 not in T.get_tags(db)


def test_rename_value(db):
    T.set_tag(db, 1, "topic", "好貓咪圖片", source="ai", confidence=0.5)
    T.set_tag(db, 2, "topic", "狗")
    T.set_tag(db, 3, "multi", ["好貓咪圖片", "狗"])
    T.set_tag(db, 4, "multi", ["小貓咪圖片", "好貓咪圖片"])
    assert T.rename_value(db, "topic", "好貓咪圖片", "小貓咪圖片") == 1
    assert T.rename_value(db, "multi", "好貓咪圖片", "小貓咪圖片") == 2
    tags = T.get_tags(db)
    assert tags[1]["topic"]["value"] == "小貓咪圖片"
    assert tags[1]["topic"]["source"] == "ai" and tags[1]["topic"]["confidence"] == 0.5
    assert tags[2]["topic"]["value"] == "狗"
    assert tags[3]["multi"]["values"] == ["小貓咪圖片", "狗"]
    assert tags[4]["multi"]["values"] == ["小貓咪圖片"]   # duplicate collapsed
    assert T.rename_value(db, "topic", "nope", "x") == 0
    assert T.rename_value(db, "topic", "狗", "狗") == 0


def test_clear_value(db):
    T.set_tag(db, 1, "topic", "X")
    T.set_tag(db, 2, "topic", "Y")
    T.set_tag(db, 3, "multi", ["X", "Y"])
    T.set_tag(db, 4, "multi", ["X"])
    assert T.clear_value(db, "topic", "X") == 1
    assert T.clear_value(db, "multi", "X") == 2
    tags = T.get_tags(db)
    assert 1 not in tags
    assert tags[2]["topic"]["value"] == "Y"
    assert tags[3]["multi"]["values"] == ["Y"]
    assert 4 not in tags   # last item removed -> row deleted


def test_drop_dimension_and_cascade(db):
    T.set_tag(db, 1, "topic", "X")
    T.set_tag(db, 2, "topic", "X")
    T.set_tag(db, 2, "other", "Z")
    assert T.drop_dimension(db, "topic") == 2
    assert T.get_tags(db) == {2: {"other": T.get_tags(db)[2]["other"]}}
    db.execute("DELETE FROM bookmarks WHERE id=2")
    db.commit()
    assert T.get_tags(db) == {}


def test_commit_false_allows_rollback(db):
    T.set_tag(db, 1, "topic", "X")
    T.rename_value(db, "topic", "X", "Y", commit=False)
    T.drop_dimension(db, "topic", commit=False)
    db.rollback()
    assert T.get_tags(db)[1]["topic"]["value"] == "X"


def test_decode_encode():
    assert T.decode_value(None) == []
    assert T.decode_value("A") == ["A"]
    assert T.decode_value('["A","B"]') == ["A", "B"]
    assert T.decode_value("[broken") == ["[broken"]
    assert T.encode_value(["A"]) == '["A"]'
    assert T.encode_value("  ") is None
