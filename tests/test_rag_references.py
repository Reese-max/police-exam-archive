import json
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qs, urlsplit

import pymupdf
import pytest

from scripts.rag import answer
from scripts.rag.build_references import build_references, main, write_references
from scripts.rag.build_index import build_index
from scripts.rag.build_corpus import build_corpus, json_text
from scripts.rag.build_source_map import build_source_map, write_json
from scripts.rag.retrieval import Retriever
from scripts.rag.update_index import MODEL, update


class FakeEmbedder:
    rag_identity = "b" * 64

    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.extend(texts)
        return [[1.0, 2.0, 3.0] for _ in texts]


class CitationClient:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return {"choices": [{"message": {"content": self.content}}]}


def _write_jsonl(path, records):
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records),
        encoding="utf-8",
    )


def _reference(identifier, question, text, **fields):
    return {
        "ref_id": identifier,
        "kind": "essay_answer",
        "group": "資訊管理",
        "subject": "數位鑑識",
        "year": 113,
        "cat": "三等",
        "topic": "數位證據保全",
        "question": question,
        "text": text,
        "laws": [],
        "source_name": "小飛象免費題庫",
        "source_url": f"https://example.org/{identifier}",
        **fields,
    }


def test_build_references_parses_essay_cards_and_slide_skip_rules(tmp_path):
    site = tmp_path / "site"
    group = site / "g08"
    subject = group / "s01"
    subject.mkdir(parents=True)
    (group / "index.html").write_text(
        "<html><h1>資訊管理</h1></html>", encoding="utf-8")
    essay = subject / "數位鑑識_申論題.html"
    essay.write_text(
        """<div class="card" id="card-7" data-year="113" data-cat="三等"
             data-topic="數位證據保全" data-tags="刑事訴訟法|警察職權行使法">
          <div class="question">如何保全數位證據？</div>
          <div class="answer">
            <p class="intro"><strong>【前言】</strong><span class="rev-content">確保證據完整。</span></p>
            <h4 class="sec-heading">（一）蒐集程序</h4>
            <div class="items-wrap"><div class="item-block">
              <div class="item-title">1. 記錄來源</div>
              <div class="item-content"><ul><li>(1) 留存操作紀錄。</li></ul></div>
            </div></div>
            <p class="conclusion"><strong>【小結】</strong><span class="rev-content">程序須可驗證。</span></p>
            <div class="refs">法條依據：刑事訴訟法</div>
          </div>
        </div>
        <div class="card" id="card-8" data-topic="缺少擬答">
          <div class="question">這張卡沒有答案</div>
        </div>""",
        encoding="utf-8",
    )

    pdf_path = subject / "數位鑑識_備考簡報_簡易版.pdf"
    document = pymupdf.open()
    pages = [
        ["執法簡報 running header", "數位證據保全", "先記錄來源、設備與時間。" * 10],
        ["執法簡報 running header", "歷屆真題擬答", "重複申論答案。" * 20],
        ["執法簡報 running header", "母題章節", "參考擬答內容如下", "重複答案。" * 20],
        ["執法簡報 running header", "圖例", "太短"],
    ]
    for lines in pages:
        page = document.new_page()
        page.insert_textbox(
            pymupdf.Rect(30, 30, 560, 800),
            "\n".join(lines),
            fontname="china-t",
            fontsize=11,
        )
    document.save(pdf_path)
    document.close()

    records, skipped = build_references(site)

    essays = [record for record in records if record["kind"] == "essay_answer"]
    slides = [record for record in records if record["kind"] == "slide"]
    assert len(essays) == len(slides) == 1
    assert essays[0]["group"] == "資訊管理"
    assert essays[0]["subject"] == "數位鑑識"
    assert essays[0]["year"] == 113
    assert essays[0]["cat"] == "三等"
    assert essays[0]["topic"] == "數位證據保全"
    assert essays[0]["question"] == "如何保全數位證據？"
    assert "前言：確保證據完整。" in essays[0]["text"]
    assert "1. 記錄來源" in essays[0]["text"]
    assert "(1) 留存操作紀錄。" in essays[0]["text"]
    assert "小結：程序須可驗證。" in essays[0]["text"]
    assert essays[0]["laws"] == ["刑事訴訟法", "警察職權行使法"]
    assert essays[0]["source_url"].endswith("/g08/s01/%E6%95%B8%E4%BD%8D%E9%91%91%E8%AD%98_%E7%94%B3%E8%AB%96%E9%A1%8C.html#card-7")
    assert "running header" not in slides[0]["text"]
    assert "數位證據保全" in slides[0]["text"]
    slide_query = parse_qs(urlsplit(slides[0]["source_url"]).query)
    assert slide_query["file"] == ["/g08/s01/數位鑑識_備考簡報_簡易版.pdf"]
    assert urlsplit(slides[0]["source_url"]).fragment == "page=1"
    assert skipped[("數位鑑識", "essay_answer", "missing_answer")] == 1
    assert skipped[("數位鑑識", "slide", "essay_duplicate")] == 2
    assert skipped[("數位鑑識", "slide", "short_or_empty")] == 1


def test_reference_ids_and_jsonl_are_deterministic_and_output_stays_outside_input(tmp_path):
    site = tmp_path / "site"
    subject = site / "g01" / "s01"
    subject.mkdir(parents=True)
    (site / "g01" / "index.html").write_text("<h1>共同科目</h1>", encoding="utf-8")
    (subject / "警察法規_申論題.html").write_text(
        '<div class="card" id="card-1"><p class="question">題目</p>'
        '<div class="answer"><p class="intro">【前言】內容</p></div></div>',
        encoding="utf-8",
    )

    first, _ = build_references(site)
    second, _ = build_references(site)
    assert first == second

    output = tmp_path / "out" / "references.jsonl"
    write_references(first, output)
    assert [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()] == first
    try:
        main(["--site-dir", str(site), "--out", str(site / "references.jsonl")])
    except SystemExit as error:
        assert error.code == 1
    else:
        raise AssertionError("The scraped input directory must remain read-only")


def test_write_references_always_writes_outputs_over_40_mib(tmp_path):
    output = tmp_path / "large-references.jsonl"
    record = _reference("large", "large question", "x" * (40 * 1024 * 1024))

    size = write_references([record], output)

    assert size > 40 * 1024 * 1024
    assert output.stat().st_size == size
    assert output.read_bytes().endswith(b"\n")


def test_reference_index_creation_upgrade_and_search_are_isolated(tmp_path):
    corpus = tmp_path / "corpus.jsonl"
    refs_path = tmp_path / "references.jsonl"
    db = tmp_path / "index.sqlite"
    question = {"question_id": "q1", "text": "既有考題內容", "stem": "既有考題"}
    _write_jsonl(corpus, [question])
    _write_jsonl(refs_path, [
        _reference("essay-one", "數位證據保全要注意什麼", "記錄來源、工具與操作過程。"),
        _reference("essay-two", "少年事件處理法保護處分有哪些", "整理保護處分種類。"),
    ])

    build_index(corpus, db, embed=False)
    with closing(sqlite3.connect(db)) as connection:
        before = connection.execute(
            "SELECT question_id, text_hash, doc_json FROM questions"
        ).fetchall()
        assert not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_docs'"
        ).fetchone()

    upgraded = build_index(corpus, db, embed=False, refs=refs_path)
    with closing(sqlite3.connect(db)) as connection:
        after = connection.execute(
            "SELECT question_id, text_hash, doc_json FROM questions"
        ).fetchall()
        assert {"ref_docs", "ref_fts", "ref_vectors"}.issubset({
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")
        })
        assert connection.execute("SELECT count(*) FROM ref_docs").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM ref_vectors").fetchone()[0] == 0
    assert before == after
    assert upgraded["refs_added"] == upgraded["refs_count"] == 2

    retriever = Retriever(db)
    try:
        assert retriever.search_refs("數位證據保全要注意什麼")[0]["ref_id"] == "essay-one"
    finally:
        retriever.close()


def test_reference_index_incremental_text_hash_and_vector_search(tmp_path):
    corpus, refs_path, db = (tmp_path / "corpus.jsonl", tmp_path / "references.jsonl",
                             tmp_path / "index.sqlite")
    _write_jsonl(corpus, [{"question_id": "q1", "text": "既有考題內容", "stem": "既有考題"}])
    first_records = [
        _reference("essay-one", "數位證據保全要注意什麼", "記錄來源與操作過程。"),
        _reference("essay-two", "消防安全設備檢修申報", "檢查期限與申報程序。"),
    ]
    _write_jsonl(refs_path, first_records)
    fake = FakeEmbedder()
    first = build_index(
        corpus, db, model="test/reference-model",
        embedder_factory=lambda _: fake, refs=refs_path,
    )
    assert first["refs_added"] == first["refs_embedded"] == 2
    assert len(fake.calls) == 3
    fake.calls.clear()

    changed_records = [
        _reference("essay-one", "數位證據保全要注意什麼", "新增雜湊驗證及操作過程紀錄。"),
        _reference("essay-two", "消防安全設備檢修申報", "檢查期限與申報程序。",
                   source_url="https://example.org/updated-source"),
    ]
    _write_jsonl(refs_path, changed_records)
    second = build_index(
        corpus, db, model="test/reference-model",
        embedder_factory=lambda _: fake, refs=refs_path,
    )
    assert second["refs_updated"] == 2
    assert second["refs_embedded"] == 1
    assert len(fake.calls) == 1
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT count(*) FROM ref_vectors").fetchone()[0] == 2
        assert json.loads(connection.execute(
            "SELECT doc_json FROM ref_docs WHERE ref_id='essay-two'"
        ).fetchone()[0])["source_url"] == "https://example.org/updated-source"

    retriever = Retriever(db, embedder=FakeEmbedder())
    try:
        assert retriever.search_refs("數位證據保全要注意什麼", k=2)[0]["ref_id"] == "essay-one"
        with pytest.raises(ValueError, match="ref min_vector_score"):
            retriever.search_refs("數位證據", min_vector_score=1.1)
    finally:
        retriever.close()

    removed_records = [changed_records[0]]
    _write_jsonl(refs_path, removed_records)
    third = build_index(
        corpus, db, model="test/reference-model",
        embedder_factory=lambda _: pytest.fail("removal-only update must not load an embedder"),
        refs=refs_path,
    )
    assert third["refs_removed"] == 1
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT ref_id FROM ref_docs").fetchall() == [("essay-one",)]
        assert connection.execute("SELECT ref_id FROM ref_vectors").fetchall() == [("essay-one",)]


def test_reference_context_budget_limit_and_citation_validation(monkeypatch):
    references = [
        _reference(f"essay-{index}", "數位證據保全", "保留原始媒體並記錄操作。")
        for index in range(1, 5)
    ]
    context = answer.build_context([], [], references)
    assert [f"[參{index}]" for index in range(1, 4)] == [
        match.group(0) for match in answer.BLOCK_PATTERN.finditer(context)
    ]
    assert "[參4]" not in context
    assert "第三方備考資料，非官方" in context
    assert len(context) <= answer.MAX_REFERENCE_CONTEXT_CHARS
    long_context = answer.build_context(
        [], [], [_reference("long", "題目", "重要內容" * answer.MAX_REFERENCE_CONTEXT_CHARS)]
    )
    assert len(long_context) <= answer.MAX_REFERENCE_CONTEXT_CHARS

    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    accepted = answer.generate_answer(
        "查詢", [], [], refs=references[:1],
        client=CitationClient("依參考架構歸納。[參1]"),
    )
    assert accepted["status"] == "ok" and accepted["citations"] == ["[參1]"]
    rejected = answer.generate_answer(
        "查詢", [], [], refs=references[:1],
        client=CitationClient("依據資料。[參2]"),
    )
    assert rejected["status"] == "untrusted"
    assert rejected["invalid_citations"] == ["[參2]"]
    assert answer._essay_reference_citations_valid(
        [{"heading": "", "text": "改寫後的要點[參1]"}], {"參": 1}
    )
    assert not answer._essay_reference_citations_valid(
        [{"heading": "", "text": "不存在的來源[參2]"}], {"參": 1}
    )

    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")

    def grade_payload(citation):
        names = ("issue_coverage", "law_accuracy", "structure", "conclusion")
        criteria = [{
            "item": name, "score": 20, "explanation": f"可參考{citation}。",
            "citations": [citation] if index == 0 else [],
        } for index, name in enumerate(names)]
        return json.dumps({"criteria": criteria, "suggestions": ["補充重點。"]}, ensure_ascii=False)

    grading_ref = references[0]
    grade_client = CitationClient(grade_payload("[參1]"))
    graded = answer.grade_essay("題目", "作答", [], [], refs=[grading_ref], client=grade_client)
    assert graded["status"] == "ok"
    assert "[參1]" in grade_client.calls[0][0][1]["content"]
    assert "第三方備考資料" in grade_client.calls[0][0][0]["content"]
    invalid_grade = answer.grade_essay(
        "題目", "作答", [], [], refs=[grading_ref],
        client=CitationClient(grade_payload("[參2]")),
    )
    assert invalid_grade["status"] == "error"


def test_space_renders_third_party_reference_sources_and_rejects_untrusted_links():
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("rag_reference_space_app", root / "space/app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    try:
        reference = _reference(
            "essay-source", "數位證據保全", "記錄證據來源與處理程序。",
            source_url="/g08/s01/數位鑑識_申論題.html#card-7",
        )
        rendered = app._chat_sources([], [], refs=[reference])
        assert rendered["metadata"]["title"].endswith("參考資料 1 筆）")
        assert "## 參考資料（小飛象免費題庫）" in rendered["content"]
        assert "[參1]" in rendered["content"]
        assert "科目：數位鑑識" in rendered["content"]
        assert "主題：數位證據保全" in rendered["content"]
        assert "113年" in rendered["content"]
        assert "https://graceful-concha-f27741.netlify.app/g08/s01/" in rendered["content"]
        assert app._SOURCE_REFERENCE.search("延續來源[參1]說明")

        reference["source_url"] = "https://attacker.example/fake"
        unsafe = app.render_references([reference])
        assert "attacker.example" not in unsafe and "開啟原始資料" not in unsafe
    finally:
        app.executor.shutdown(wait=True)


def test_update_index_without_refs_preserves_reference_tables(tmp_path):
    root = tmp_path / "repo"
    paper = root / "考古題庫/行政警察/115年/警察法規/試題.json"
    paper.parent.mkdir(parents=True)
    paper.write_text(json.dumps({
        "questions": [{"number": 1, "type": "essay", "stem": "舊索引中的考題"}],
    }, ensure_ascii=False), encoding="utf-8")
    catalog = root / "rag/moex_catalog.json"
    entry = {
        "year": 115,
        "exam_code": "115060",
        "exam_name": "115年警察特種考試",
        "category_code": "501",
        "category_name": "行政警察",
        "category_exam": "警察人員考試三等考試",
        "subject_code": "0102",
        "subject_name": "警察法規",
        "question_pdf_url": (
            "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx"
            "?t=Q&code=115060&c=501&s=0102&q=1"
        ),
        "answer_pdf_url": None,
    }
    write_json(catalog, {"schema_version": 1, "pages": [], "entries": [entry]})
    source_map, _ = build_source_map(root)
    source_path = tmp_path / "source_map.json"
    write_json(source_path, source_map)
    corpus_records, _ = build_corpus(root / "考古題庫", source_path)
    corpus = tmp_path / "initial-corpus.jsonl"
    corpus.write_text("".join(json_text(record) + "\n" for record in corpus_records),
                      encoding="utf-8")
    db = tmp_path / "old-index.sqlite"
    fake = FakeEmbedder()
    refs_path = root / "rag/references.jsonl"
    refs_path.parent.mkdir(parents=True, exist_ok=True)
    original_ref = _reference("legacy-ref", "舊參考資料", "保留既有參考資料內容。")
    _write_jsonl(refs_path, [original_ref])
    build_index(corpus, db, model=MODEL, embedder_factory=lambda _: fake, refs=refs_path)
    with closing(sqlite3.connect(db)) as connection:
        old_ids = connection.execute("SELECT question_id FROM questions").fetchall()
        before_refs = {
            "ref_docs": connection.execute(
                "SELECT ref_id, text_hash, doc_json FROM ref_docs ORDER BY ref_id"
            ).fetchall(),
            "ref_fts": connection.execute(
                "SELECT ref_id, text FROM ref_fts ORDER BY ref_id"
            ).fetchall(),
            "ref_vectors": connection.execute(
                "SELECT ref_id, embedding FROM ref_vectors ORDER BY ref_id"
            ).fetchall(),
        }

    _write_jsonl(refs_path, [
        _reference("replacement-ref", "新的參考資料", "這份資料不得隱式寫入索引。"),
    ])
    paper.write_text(json.dumps({
        "questions": [
            {"number": 1, "type": "essay", "stem": "舊索引中的考題"},
            {"number": 2, "type": "essay", "stem": "新增的考古題"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    result = update(root, db, embedder_factory=lambda _: fake)

    assert result["index_changed"]
    assert result["added"] >= 1
    assert result["refs_added"] == result["refs_updated"] == result["refs_removed"] == 0
    with closing(sqlite3.connect(db)) as connection:
        question_ids = connection.execute("SELECT question_id FROM questions").fetchall()
        assert set(old_ids).issubset(question_ids)
        after_refs = {
            "ref_docs": connection.execute(
                "SELECT ref_id, text_hash, doc_json FROM ref_docs ORDER BY ref_id"
            ).fetchall(),
            "ref_fts": connection.execute(
                "SELECT ref_id, text FROM ref_fts ORDER BY ref_id"
            ).fetchall(),
            "ref_vectors": connection.execute(
                "SELECT ref_id, embedding FROM ref_vectors ORDER BY ref_id"
            ).fetchall(),
        }
    assert after_refs == before_refs

    refreshed = update(root, db, refs=refs_path, embedder_factory=lambda _: fake)
    assert refreshed["refs_added"] == refreshed["refs_embedded"] == 1
    assert refreshed["refs_removed"] == 1
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT ref_id FROM ref_docs").fetchall() == [("replacement-ref",)]
