import json
import sqlite3

import pytest

from scripts.rag.question_articles import VERSION, build_question_articles, _explicit_matches
from scripts.rag.retrieval import vector_blob, law_aliases


LAW = "警察職權行使法"


def fake_index():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE questions (question_id TEXT PRIMARY KEY, text_hash TEXT, doc_json TEXT);
        CREATE TABLE vectors (vector_id TEXT PRIMARY KEY, text TEXT, embedding BLOB);
        CREATE TABLE question_vectors (question_id TEXT, vector_id TEXT);
        CREATE TABLE law_articles (id TEXT PRIMARY KEY, law_name TEXT, article_no TEXT, content TEXT);
        CREATE TABLE law_vectors (article_id TEXT PRIMARY KEY, embedding BLOB);
    """)
    for i in range(1, 4):
        article_id = f"law:{i}"
        db.execute("INSERT INTO law_articles VALUES (?, ?, ?, ?)",
                   (article_id, LAW, f"第{i}條", f"條文內容{i}"))
        vector = [1.0, 0.0] if i == 1 else [0.0, 1.0] if i == 2 else [-1.0, 0.0]
        db.execute("INSERT INTO law_vectors VALUES (?, ?)", (article_id, vector_blob(vector)))
    db.execute("INSERT INTO law_articles VALUES ('law:11-1', ?, '第11-1條', '條文內容十一之一')", (LAW,))
    db.execute("INSERT INTO law_vectors VALUES ('law:11-1', ?)", (vector_blob([0.0, -1.0]),))
    docs = {
        "abbr": {"stem": "警職法第十一條之一之規定為何？", "options": {"A": "選項"}},
        "full": {"stem": "依警察職權行使法第 2 條，何者正確？"},
        "vector": {"stem": "無條文引述的問題"},
        "weak": {"stem": "另一題"},
    }
    for question_id, doc in docs.items():
        db.execute("INSERT INTO questions VALUES (?, '', ?)",
                   (question_id, json.dumps(doc, ensure_ascii=False)))
    vectors = {"vector": [0.0, 1.0], "weak": [1.0, 1.0]}
    for question_id, vector in vectors.items():
        vector_id = f"q:{question_id}:000000"
        db.execute("INSERT INTO vectors VALUES (?, '', ?)", (vector_id, vector_blob(vector)))
        db.execute("INSERT INTO question_vectors VALUES (?, ?)", (question_id, vector_id))
    return db


def test_explicit_alias_chinese_and_subarticle_and_idempotence():
    db = fake_index()
    assert build_question_articles(db, min_score=0.8) == 3
    rows = db.execute("SELECT question_id, article_id, method FROM question_articles "
                      "WHERE method='explicit' ORDER BY question_id").fetchall()
    assert rows == [
        ("abbr", "law:11-1", "explicit"),
        ("full", "law:2", "explicit"),
    ]
    assert build_question_articles(db, min_score=0.8) == 3
    assert db.execute("SELECT count(*) FROM question_articles").fetchone()[0] == 3
    assert json.loads(db.execute("SELECT value FROM meta WHERE key='question_articles_version'").fetchone()[0]) == VERSION


def test_vector_top_match_and_below_threshold_is_skipped():
    db = fake_index()
    build_question_articles(db, min_score=0.75)
    rows = db.execute("SELECT question_id, article_id, method, score FROM question_articles").fetchall()
    assert rows == [("abbr", "law:11-1", "explicit", 1.0),
                    ("full", "law:2", "explicit", 1.0),
                    ("vector", "law:2", "vector", 1.0)]
    build_question_articles(db, min_score=1.01)
    assert db.execute("SELECT count(*) FROM question_articles WHERE method='vector'").fetchone()[0] == 0


def test_law_name_matching_prefers_longest_non_overlapping_name():
    names = {"入出國及移民法", "民法"}
    matches = _explicit_matches("依入出國及移民法第38條規定", names, law_aliases())
    assert matches == {("入出國及移民法", "第38條")}


def test_explicit_articles_bind_only_to_nearest_law_in_same_sentence():
    names = {LAW, "民法"}
    aliases = law_aliases()
    assert _explicit_matches(f"依{LAW}第2條，同法第3條", names, aliases) == {
        (LAW, "第2條"), (LAW, "第3條")
    }
    assert _explicit_matches(f"依{LAW}。第2條", names, aliases) == set()
    assert _explicit_matches(f"依民法，依{LAW}第2條", names, aliases) == {(LAW, "第2條")}


def test_named_vector_search_is_law_scoped_and_english_is_skipped():
    db = fake_index()
    db.execute("INSERT INTO law_articles VALUES ('civil:1', '民法', '第1條', '民法條文')")
    db.execute("INSERT INTO law_vectors VALUES ('civil:1', ?)", (vector_blob([0.8, 0.6]),))
    docs = {
        "named": {"stem": f"{LAW}相關規定與程序"},
        "english": {"stem": "Which rule applies to the officer in this situation?"},
    }
    for question_id, doc in docs.items():
        db.execute("INSERT INTO questions VALUES (?, '', ?)",
                   (question_id, json.dumps(doc, ensure_ascii=False)))
    for question_id, vector in {"named": [0.8, 0.6], "english": [0.0, 1.0]}.items():
        vector_id = f"q:{question_id}:000000"
        db.execute("INSERT INTO vectors VALUES (?, '', ?)", (vector_id, vector_blob(vector)))
        db.execute("INSERT INTO question_vectors VALUES (?, ?)", (question_id, vector_id))

    build_question_articles(db)
    named = db.execute("SELECT article_id, method, score FROM question_articles WHERE question_id='named'").fetchone()
    assert named[:2] == ("law:1", "vector")
    assert named[2] == pytest.approx(0.8)
    assert db.execute("SELECT count(*) FROM question_articles WHERE question_id='english'").fetchone()[0] == 0


def test_enforcement_rules_article_is_not_the_act_article():
    laws = {"人口販運防制法"}
    assert _explicit_matches("依人口販運防制法施行細則第6條，下列何者正確？", laws, {}) == set()
    assert _explicit_matches("依人口販運防制法第6條，下列何者正確？", laws, {}) == {("人口販運防制法", "第6條")}
