import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from scripts.rag import eval_essay

ROOT = Path(__file__).resolve().parents[1]
SET_PATH = ROOT / "rag" / "essay_eval_set.jsonl"
LAWS_PATH = ROOT / "rag" / "laws.jsonl"


def _item(**overrides):
    item = {
        "id": "t01",
        "source": "x",
        "question": "試說明查證身分要件與措施。",
        "kind": "解釋",
        "subject": "警察法規",
        "sub_questions": 2,
        "must_cite": [{"law": "警察職權行使法", "article": "第6條"},
                      {"law": "警察職權行使法", "article": "第7條"}],
        "key_points": ["查證身分", "要件", "措施"],
    }
    item.update(overrides)
    return item


def _essay(text, *, title="擬答", requirements="__absent__", layout=None,
           unverified=(), sections=None, heading="一、說明"):
    if sections is None:
        sections = [{"id": "s1", "heading": heading, "text": text}]
    essay = {"title": title, "sections": sections,
             "layout": layout, "unverified_articles": list(unverified)}
    if requirements != "__absent__":
        essay["requirements"] = requirements
    return essay


def score(text_or_essay, item=None, max_lines=44):
    essay = text_or_essay if isinstance(text_or_essay, dict) else _essay(text_or_essay)
    return eval_essay.score_essay(essay, item or _item(), max_lines=max_lines)


def test_must_cite_named_law_hit_and_miss():
    result = score("依警察職權行使法第6條規定查證身分。")
    assert result["must_cite_hit"] == 1
    assert result["must_cite_total"] == 2
    assert result["must_cite_missed"] == ["警察職權行使法第7條"]


def test_must_cite_tolerates_spacing_variants():
    result = score("依警察職權行使法 第 6 條、第 7 條 之規定。")
    assert result["must_cite_hit"] == 2


def test_must_cite_same_law_reference_counts():
    result = score("依警察職權行使法第6條發動；其措施見同法第 7 條。")
    assert result["must_cite_hit"] == 2


def test_must_cite_ben_fa_reference_counts():
    result = score("依警察職權行使法規定，警察得依本法第6條及第7條查證身分。")
    assert result["must_cite_hit"] == 2


def test_must_cite_article_under_other_law_does_not_count():
    result = score("依行政執行法第6條及第7條辦理。")
    assert result["must_cite_hit"] == 0


def test_must_cite_bare_article_uses_last_named_law():
    result = score("警察職權行使法就查證身分設有規範，其中第6條及第7條最為關鍵。")
    assert result["must_cite_hit"] == 2


def test_must_cite_bare_article_without_any_law_counts_leniently():
    result = score("依第 6 條及第 7 條，警察得查證身分。")
    assert result["must_cite_hit"] == 2


def test_must_cite_law_aliases_count():
    # 簡稱以 scripts/rag/retrieval.py 的 law_aliases() 為準：刑訴→刑事訴訟法、警職法→警察職權行使法
    item = _item(must_cite=[{"law": "刑事訴訟法", "article": "第131-1條"}])
    assert score("依刑訴法第 131-1 條規定同意搜索。", item)["must_cite_hit"] == 1
    assert score("依刑事訴訟法第 131-1 條規定同意搜索。", item)["must_cite_hit"] == 1
    item = _item(must_cite=[{"law": "警察職權行使法", "article": "第6條"}])
    assert score("依警職法第6條查證身分。", item)["must_cite_hit"] == 1


def test_must_cite_alias_mention_redirects_same_law():
    # 只提到簡稱未帶條號，後面的「同法」也應指向該簡稱的全名
    item = _item(must_cite=[{"law": "警察職權行使法", "article": "第6條"},
                            {"law": "刑事訴訟法", "article": "第131-1條"}])
    result = score("依警察職權行使法第6條查證身分；刑訴法另有規範，同法第 131-1 條同意搜索。", item)
    assert result["must_cite_hit"] == 2


def test_must_cite_same_law_reference_carries_across_sections():
    essay = _essay(None, sections=[
        {"id": "s1", "heading": "一、要件", "text": "依警察職權行使法第6條查證身分。"},
        {"id": "s2", "heading": "二、措施", "text": "其措施，同法第 7 條定有明文。"}])
    assert score(essay)["must_cite_hit"] == 2


def test_must_cite_same_law_refers_to_law_named_in_previous_section():
    item = _item(must_cite=[{"law": "警察職權行使法", "article": "第7條"},
                            {"law": "行政執行法", "article": "第7條"}])
    essay = _essay(None, sections=[
        {"id": "s1", "heading": "一", "text": "依行政執行法第3條實施即時強制。"},
        {"id": "s2", "heading": "二", "text": "其程序，同法第 7 條另有規定。"}])
    result = score(essay, item)
    assert result["must_cite_hit"] == 1
    assert result["must_cite_missed"] == ["警察職權行使法第7條"]


def test_must_cite_dash_style_article_matches_zhi_form():
    item = _item(must_cite=[{"law": "刑事訴訟法", "article": "第131-1條"}])
    assert score("刑事訴訟法第131條之1規定，經自願性同意之搜索得不使用搜索票。", item)["must_cite_hit"] == 1
    assert score("依刑事訴訟法第 131-1 條規定同意搜索。", item)["must_cite_hit"] == 1
    assert score("依刑事訴訟法第131條規定逕行搜索。", item)["must_cite_hit"] == 0


def test_must_cite_switches_when_another_law_is_named():
    text = "警察職權行使法第6條規定查證身分；行政執行法第7條則屬即時強制。"
    result = score(text)
    assert result["must_cite_hit"] == 1


def test_requirements_all_mapped():
    essay = _essay("內容", requirements=[{"id": "r1", "ask": "要件", "sectionIds": ["s1"]},
                                       {"id": "r2", "ask": "措施", "sectionIds": ["s1"]}])
    result = score(essay)
    assert result["requirements_present"] is True
    assert result["requirements_covered"] is True
    assert result["requirements_match_sub_questions"] is True
    assert result["requirements_uncovered"] == []


def test_requirements_missing_section_or_id_uncovered():
    sections = [{"id": "s1", "heading": "一", "text": "內容"}]
    essay = _essay(None, sections=sections,
                   requirements=[{"id": "r1", "sectionIds": ["s1", "s9"]},
                                 {"id": "r2", "sectionIds": []},
                                 {"ask": "沒寫id", "sectionIds": ["s1"]}])
    result = score(essay)
    assert result["requirements_covered"] is False
    assert result["requirements_uncovered"] == ["r1", "r2"]
    assert result["requirements_match_sub_questions"] is False


def test_requirements_absent_or_empty_not_evaluable():
    assert score(_essay("內容"))["requirements_covered"] is None
    assert score(_essay("內容"))["requirements_match_sub_questions"] is None
    empty = score(_essay("內容", requirements=[]))
    assert empty["requirements_present"] is True
    assert empty["requirements_covered"] is False
    assert empty["requirements_match_sub_questions"] is False


def test_key_points_hit_and_miss():
    result = score("查證身分之要件規定嚴格。")
    assert result["key_points_hit"] == 2
    assert result["key_points_total"] == 3
    assert result["key_points_missed"] == ["措施"]


def test_unverified_count():
    assert score(_essay("內容", unverified=["第 9 條", "第 10 條"]))["unverified_count"] == 2
    assert score(_essay("內容"))["unverified_count"] == 0


def test_overflow_null_without_layout():
    assert score(_essay("內容"))["overflow"] is None


def test_overflow_flags():
    assert score(_essay("內容", layout={"fits": False, "totalLines": 46}))["overflow"] is True
    assert score(_essay("內容", layout={"fits": True, "totalLines": 44}))["overflow"] is False
    assert score(_essay("內容", layout={"fits": True, "totalLines": 50}))["overflow"] is True


def test_simplified_chars_counted():
    # 「询问」（簡體「詢問」）計 2 字；「范」有姓氏歧義不在單字表，繁體不計。
    assert score("程序要符合询问與要件。")["simplified_chars"] == 2
    assert score("程序要符合詢問與要件。")["simplified_chars"] == 0


def _eval_set():
    return [json.loads(line) for line in SET_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


_LLM_ENV = ("RAG_LLM_API_KEY", "RAG_LLM_BASE_URL", "RAG_LLM_MODEL", "RAG_LLM_REASONING_EFFORT",
            "RAG_LLM_FALLBACK_API_KEY", "RAG_LLM_FALLBACK_BASE_URL", "RAG_LLM_FALLBACK_MODEL",
            "RAG_LLM_FALLBACK_REASONING_EFFORT")
_ESSAY_ENV = ("RAG_ESSAY_MCP_URL", "RAG_ESSAY_MCP_TOKEN")


def _write_set(tmp_path, items):
    path = tmp_path / "set.jsonl"
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items),
                    encoding="utf-8")
    return path


def _write_essays(tmp_path, essays):
    directory = tmp_path / "essays"
    directory.mkdir()
    for item_id, essay in essays.items():
        (directory / f"{item_id}.json").write_text(
            json.dumps(essay, ensure_ascii=False), encoding="utf-8")
    return directory


def test_essays_mode_writes_report_without_app(tmp_path, monkeypatch):
    for key in (*_LLM_ENV, *_ESSAY_ENV):
        monkeypatch.delenv(key, raising=False)
    sys.modules.pop("app", None)
    set_path = _write_set(tmp_path, [_item()])
    essays = _write_essays(tmp_path, {
        "t01": _essay("依警察職權行使法第6條查證身分，其要件與措施見同法第 7 條。")})
    report_path = tmp_path / "report.json"
    assert eval_essay.main(
        ["--essays", str(essays), "--set", str(set_path), "--report", str(report_path)]) == 0
    assert report_path.is_file()
    assert "app" not in sys.modules


def test_report_fields(tmp_path, monkeypatch):
    for key in (*_LLM_ENV, *_ESSAY_ENV):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RAG_LLM_API_KEY", "k1")
    monkeypatch.setenv("RAG_LLM_MODEL", "m-one")
    monkeypatch.setenv("RAG_LLM_FALLBACK_API_KEY", "k2")
    monkeypatch.setenv("RAG_LLM_FALLBACK_MODEL", "m-two")
    set_path = _write_set(tmp_path, [_item()])
    essays = _write_essays(tmp_path, {
        "t01": _essay("依警察職權行使法第6條查證身分，其要件與措施見同法第 7 條。")})
    report_path = tmp_path / "report.json"
    assert eval_essay.main(
        ["--essays", str(essays), "--set", str(set_path), "--report", str(report_path)]) == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["generated_at"]
    assert report["models"] == ["m-one", "m-two"]
    assert report["prompt_sha256"] == hashlib.sha256(
        eval_essay.ESSAY_SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert report["mode"] == "score"
    [entry] = report["items"]
    assert entry["id"] == "t01"
    assert entry["score"]["must_cite_hit"] == 2
    assert entry["score"]["key_points_hit"] == 3
    assert report["totals"]["questions"] == 1 and report["totals"]["scored"] == 1
    assert report["totals"]["must_cite_hit"] == 2 and report["totals"]["must_cite_total"] == 2
    assert report["totals"]["key_points_hit"] == 3 and report["totals"]["key_points_total"] == 3


def test_generate_requires_essay_config_before_any_setup(tmp_path, monkeypatch, capsys):
    for key in (*_LLM_ENV, *_ESSAY_ENV):
        monkeypatch.delenv(key, raising=False)
    sys.modules.pop("app", None)
    called = []
    monkeypatch.setattr(eval_essay, "_generate", lambda *a, **k: called.append((a, k)))
    set_path = _write_set(tmp_path, [_item()])
    with pytest.raises(SystemExit) as excinfo:
        eval_essay.main(["--generate", "--set", str(set_path),
                         "--out", str(tmp_path / "out"), "--db", str(tmp_path / "none.sqlite")])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "RAG_LLM_API_KEY" in err
    assert "RAG_ESSAY_MCP_URL" in err and "RAG_ESSAY_MCP_TOKEN" in err
    assert not called
    assert "app" not in sys.modules


def test_eval_set_shape():
    items = _eval_set()
    assert len(items) == 10
    assert [item["id"] for item in items] == [f"e{number:02d}" for number in range(1, 11)]
    for item in items:
        assert set(item) == {"id", "source", "question", "kind", "subject",
                             "sub_questions", "must_cite", "key_points"}
        assert item["kind"] in ("解釋", "比較", "案例", "對策")
        assert isinstance(item["sub_questions"], int) and item["sub_questions"] >= 1
        assert item["question"].strip()
        assert 3 <= len(item["key_points"]) <= 6
        for cite in item["must_cite"]:
            assert set(cite) == {"law", "article"}


def test_eval_set_kind_coverage_and_subjects():
    items = _eval_set()
    for kind in ("解釋", "比較", "案例", "對策"):
        assert sum(item["kind"] == kind for item in items) >= 2, kind
    assert len({item["subject"] for item in items}) >= 6
    assert sum(not item["must_cite"] for item in items) >= 2


def test_eval_set_must_cite_exists_in_laws():
    articles = set()
    for line in LAWS_PATH.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        articles.add((record["law_name"], record["article_no"]))
    for item in _eval_set():
        for cite in item["must_cite"]:
            assert (cite["law"], cite["article"]) in articles, (item["id"], cite)


def test_eval_set_questions_match_source_verbatim():
    for item in _eval_set():
        path, marker = item["source"].rsplit("#題", 1)
        data = json.loads((ROOT / path.replace("/", os.sep)).read_text(encoding="utf-8"))
        stems = [q["stem"] for q in data.get("questions", [])
                 if str(q.get("number")) == marker and q.get("type") == "essay"]
        assert stems == [item["question"]], item["id"]


def test_generate_keeps_space_retriever_on_its_executor_thread(tmp_path, monkeypatch):
    # Space opens SQLite on `executor`; a connection opened on another thread cannot be used there.
    import threading
    import types
    from concurrent.futures import ThreadPoolExecutor

    owner = {}
    fake = types.ModuleType("app")
    fake.executor = ThreadPoolExecutor(max_workers=1)
    fake.ESSAY_LAW_K = 8

    class Retriever:
        def close(self):
            assert threading.get_ident() == owner["thread"], "retriever closed off its thread"

    def initialize(db):
        owner["thread"] = threading.get_ident()
        fake.retriever = Retriever()

    def search_turn(question, laws=None):
        def search():
            assert threading.get_ident() == owner["thread"], "retriever used off its thread"
            return [], []
        found = fake.executor.submit(search).result()
        return (*found, 0, "")

    fake.retriever = None
    fake.initialize = initialize
    fake._search_turn = search_turn
    fake._search_refs = lambda question: fake.executor.submit(lambda: [{"ref": question}]).result()
    monkeypatch.setitem(sys.modules, "app", fake)
    given = []
    monkeypatch.setattr(eval_essay, "generate_essay", lambda q, r, l, refs=(): given.append(refs) or {
        "status": "ok", "essay": {"title": f"t{len(given)}", "sections": []}})
    monkeypatch.setattr(eval_essay, "essay_enabled", lambda: True)
    eval_set, report = tmp_path / "set.jsonl", tmp_path / "report.json"
    eval_set.write_text(json.dumps(_item(id="e01", question="題目"), ensure_ascii=False), encoding="utf-8")
    assert eval_essay.main(["--set", str(eval_set), "--generate", "--runs", "2", "--out", str(tmp_path / "out"),
                            "--report", str(report), "--db", str(tmp_path / "index.sqlite")]) == 0
    assert given == [[{"ref": "題目"}]] * 2  # the site gives the model these reference notes too
    assert [json.loads((tmp_path / f"out/run{n}/e01.json").read_text(encoding="utf-8"))["title"]
            for n in (1, 2)] == ["t1", "t2"]
    runs = json.loads(report.read_text(encoding="utf-8"))["runs"]
    assert len(runs) == 2 and all(run["items"][0]["seconds"] >= 0 for run in runs)


def test_a_printable_sheet_over_its_points_cap_is_not_an_overflow():
    over_cap = score(_essay("內容", layout={"fits": False, "sheetFits": True, "totalLines": 40}))
    assert over_cap["overflow"] is False and over_cap["over_points_cap"] is True
    assert score(_essay("內容", layout={"fits": False, "sheetFits": False, "totalLines": 44}))["overflow"] is True
