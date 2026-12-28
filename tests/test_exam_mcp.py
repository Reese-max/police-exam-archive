"""The MCP tools over the question bank (space/exam_mcp.py)."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _question(number, **extra):
    return {"question_id": f"{number:016x}", "type": "choice", "stem": f"第{number}題 題幹", "answer": "B",
            "options": {"A": "甲", "B": "乙"}, "score": 1, "articles": [],
            "appears_in": [{"year": 114, "category": "行政警察", "subject": "警察法規", "number": number}], **extra}


LAWS = [("警察職權行使法", "第10條", "第二章", "第十條內容"), ("警察職權行使法", "第2條", "第一章", "第二條內容"),
        ("警察職權行使法", "第1條", "第一章", "第一條內容"), ("警察職權行使法", "第29條", "第四章", "表示異議"),
        ("個人資料保護法", "第6條", "", "特種個資"), ("民法", "第1條", "", "民事"), ("警察法", "第1條", "", "依據"),
        ("入出國及移民法", "第1條", "", "移民"), ("警械使用條例", "第1條", "", "警械"),
        ("羈押法", "第1條", "", "看守所")]


class FakeRetriever:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute("CREATE TABLE law_articles(law_name, article_no, chapter, content)")
        self.connection.executemany("INSERT INTO law_articles VALUES (?,?,?,?)", LAWS)
        self.questions, self.calls, self.law_calls, self.threads = [_question(n) for n in range(1, 9)], [], [], set()

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return self.questions[:kwargs["k"]]

    def search_laws(self, query, **kwargs):
        self.law_calls.append((query, kwargs))
        self.threads.add(threading.get_ident())
        return self.get_laws([("警察職權行使法", "第29條")])

    def get_laws(self, identities):
        rows = {(row[0], row[1]): row for row in LAWS}
        return [{"law_name": name, "article_no": article, "chapter": rows[name, article][2], "pcode": "D0080145",
                 "content": rows[name, article][3], "law_modified_date": "20110427"}
                for name, article in identities if (name, article) in rows]

    def get_by_ids(self, identifiers, **_kwargs):
        return [item for identifier in identifiers for item in self.questions if item["question_id"] == identifier]

    def article_frequency(self, law_name, **kwargs):
        self.calls.append((law_name, kwargs))
        return [{"article_no": "第29條", "content": "表示異議", "count": 3, "year_distribution": {"114": 3},
                 "questions": [{"question_id": "a"}, {"question_id": "a"}, {"question_id": "b"}]}]


@pytest.fixture
def app(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    module = _load("rag_space_app_mcp", ROOT / "space/app.py")
    module.retriever = module.executor.submit(FakeRetriever).result()
    module.options, module.mode, module.law_min_score = {"vector_weight": 1, "rrf_k": 60}, "hybrid", 0.5
    yield module
    module.executor.shutdown(wait=True)


@pytest.fixture
def call(app):
    tools = _load("exam_mcp_under_test", ROOT / "space/exam_mcp.py").Tools(app)
    return lambda name, **arguments: app.executor.submit(getattr(tools, name), **arguments).result()


def test_a_quiz_withholds_every_answer_and_grading_returns_them(app, call):
    app.retriever.questions[0]["articles"] = [{"law_name": "警察職權行使法", "article_no": "第29條", "method": "explicit"}]
    quiz = call("make_quiz", topic="警察職權行使法", count=3)
    assert len(quiz["questions"]) == 3
    assert not any("answer" in key or key == "source" for item in quiz["questions"] for key in item)
    ids = [f"{number:016x}" for number in (1, 2, 3)]
    graded = call("grade_quiz", answers=[{"question_id": ids[0], "answer": "A"}, {"question_id": ids[1], "answer": "ｂ"},
                                         {"question_id": ids[2], "answer": ""}, {"question_id": "f" * 16, "answer": "A"}])
    assert (graded["score"], graded["total"], graded["missing"]) == (1, 3, ["f" * 16])
    assert [row["correct"] for row in graded["results"]] == [False, True, False]
    assert graded["results"][0]["official_answer"] == "B" and graded["results"][2]["your_answer"] == "未作答"
    assert graded["results"][0]["articles"][0]["article_no"] == "第29條"
    assert "articles" not in graded["results"][1]


def test_a_quiz_drops_questions_only_vector_search_found(app, call):
    for item in app.retriever.questions[2:]:
        item["score"] = 0.001
    quiz = call("make_quiz", topic="正當防衛", count=5)
    assert len(quiz["questions"]) == 2 and quiz["notes"] == ["只找到 2 題符合條件的選擇題。"]
    for item in app.retriever.questions:
        item["score"] = 0.001
    assert "可能不切題" in call("make_quiz", topic="正當防衛", count=5)["notes"][0]


def test_categories_accept_generic_and_short_names(app, call):
    call("search_exam_questions", query="臨檢", categories=["行政警察", "刑事"], years=[114], question_type="essay")
    filters = app.retriever.calls[-1][1]
    assert filters["categories"] == {"行政警察", "行政警察學系", "刑事警察", "刑事警察學系"}
    assert filters["years"] == {114} and filters["question_types"] == {"essay"}
    call("make_quiz", topic="臨檢", categories=["行政警察"], years=[113])
    assert app.retriever.calls[-1][1]["categories"] == {"行政警察", "行政警察學系"}
    assert app.retriever.calls[-1][1]["years"] == {113}
    call("article_frequency", law_name="警職法", categories=["行政警察"])
    assert app.retriever.calls[-1][1]["categories"] == {"行政警察", "行政警察學系"}
    with pytest.raises(ValueError, match="廚師.*可用：.*行政警察"):
        call("search_exam_questions", query="臨檢", categories=["廚師"])


def test_a_whole_law_is_read_in_article_order_and_continued(app, call):
    law = call("get_law_articles", law_name="警職法")
    assert [row["article_no"] for row in law["articles"]] == ["第1條", "第2條", "第10條", "第29條"]
    assert [row.get("chapter") for row in law["articles"]] == ["第一章", None, "第二章", "第四章"]
    assert law["url"].endswith("LawAll.aspx?pcode=D0080145") and "next_article" not in law
    tools = _load("exam_mcp_small", ROOT / "space/exam_mcp.py")
    tools.MAX_LAW_CHARS = 10
    small = tools.Tools(app)
    first = app.executor.submit(small.get_law_articles, "警職法").result()
    assert first["next_article"] == "第10條"
    rest = app.executor.submit(small.get_law_articles, "警職法", start_article="第10條").result()
    assert [row["article_no"] for row in rest["articles"]] == ["第10條", "第29條"]


def test_a_law_is_never_mistaken_for_another_whose_name_it_contains(call):
    for name, law in (("移民法", "入出國及移民法"), ("《警職法》", "警察職權行使法"), ("民法", "民法")):
        assert call("get_law_articles", law_name=name)["law_name"] == law
    for name in ("國民法官法", "難民法", "警察職權行使法施行細則", "警察法施行細則"):
        with pytest.raises(ValueError, match="資料庫沒有"):
            call("get_law_articles", law_name=name)
        with pytest.raises(ValueError, match="資料庫沒有"):
            call("article_frequency", law_name=name)


def test_a_cut_list_of_articles_names_the_ones_left(app):
    module = _load("exam_mcp_cut", ROOT / "space/exam_mcp.py")
    module.MAX_LAW_CHARS = 10
    law = app.executor.submit(module.Tools(app).get_law_articles, "警職法", articles=["29", "10", "2"]).result()
    assert [row["article_no"] for row in law["articles"]] == ["第29條", "第10條"]
    assert law["remaining"] == ["第2條"] and "next_article" not in law and "missing" not in law


def test_the_paper_of_the_requested_track_is_cited_first(app, call):
    paper = {"year": 114, "subject": "警察法規", "number": 1}
    app.retriever.questions = [_question(1, appears_in=[
        {**paper, "category": "交通學系交通組"}, {**paper, "category": "行政警察", "year": 110}, {**paper, "category": "行政警察"}])]
    found = call("search_exam_questions", query="臨檢", categories=["行政警察"], years=[114])["questions"][0]
    assert (found["appears_in"]["category"], found["appears_in"]["year"]) == ("行政警察", 114)
    assert found["source"].startswith("114／") and "行政警察" in found["source"]


def test_a_named_law_is_searched_from_inside(app, call):
    """Its name matched every one of its articles and drowned the rest of the question."""
    for query, rest, law in (
            ("警察職權行使法 查證身分之要件", "查證身分之要件", "警察職權行使法"), ("警職法的管束要件", "管束要件", "警察職權行使法"),
            ("警察法規中的警職法如何救濟", "警察法規中的 如何救濟", "警察職權行使法"), ("查證身分之要件", "查證身分之要件", None),
            ("警察法與警職法的差別", "警察法與警職法的差別", None), ("警察法施行細則的規定", "警察法施行細則的規定", None),
            ("國民法官如何選任", "國民法官如何選任", None), ("羈押法定期間多久", "羈押法定期間多久", None),
            ("警職法第6條規定什麼？", "警職法第6條規定什麼？", None)):
        found = call("search_laws", query=query)
        asked, options = app.retriever.law_calls[-1]
        assert (asked, options.get("law_name")) == (rest, law), query
        assert ("notes" in found) == (query.startswith("警察職權行使法 "))
    for query, rest in (("如何救濟", "如何救濟"), ("警察職權行使法 如何救濟", "如何救濟"), ("警職法", "警職法"),
                        ("警察法的規定", "警察法的規定")):
        call("search_laws", query=query, law_name="警職法")
        assert app.retriever.law_calls[-1][0] == rest
        assert app.retriever.law_calls[-1][1]["law_name"] == "警察職權行使法"
    for query in ("第2條", "第 2 條 警察的定義"):
        found = call("search_laws", query=query, law_name="警職法")
        assert [row["article_no"] for row in found["articles"]] == ["第2條", "第29條"]
    found = call("search_laws", query="警察職權行使法第2條的警察定義")
    assert [row["article_no"] for row in found["articles"]] == ["第2條", "第29條"]
    app.law_k = 3
    laws = app.executor.submit(app._search_data, "警職法 查證身分").result()[1]
    assert app.retriever.law_calls[-1][1]["law_name"] == "警察職權行使法" and laws


def test_a_law_named_as_background_does_not_hide_the_others(app, call, monkeypatch):
    """警察觸犯刑法會停職嗎 is answered by another law, which plain search finds first."""
    rows = {"plain": [("甲法", "第1條"), ("警察職權行使法", "第2條")],
            "inside": [("警察職權行使法", "第29條"), ("警察職權行使法", "第2條")]}

    def search_laws(query, law_name=None, **kwargs):
        app.retriever.law_calls.append((query, law_name))
        return [{"law_name": law, "article_no": article, "content": "條文"}
                for law, article in rows["inside" if law_name else "plain"]]

    monkeypatch.setattr(app.retriever, "search_laws", search_laws)

    def ask(query):
        app.retriever.law_calls.clear()
        found = call("search_laws", query=query)
        return [row["article_no"] for row in found["articles"]], "notes" in found

    assert ask("警職法盤查時發現通緝犯可以逮捕嗎") == (["第1條", "第29條", "第2條"], False)
    rows["plain"].reverse()  # the named law first: its own articles lead, the other law still shows
    assert ask("警職法盤查時發現通緝犯可以逮捕嗎") == (["第29條", "第1條", "第2條"], False)
    rows["plain"].reverse()
    assert ask("警職法 盤查") == (["第29條", "第2條"], True)  # the name set apart can only mean that law
    for plain in ("觸犯警職法會停職嗎", "112年警職法的考題", "請列出警職法申論題"):
        assert ask(plain) == (["第1條", "第2條"], False), plain
        assert app.retriever.law_calls == [(plain, None)]
    for query in ("觸犯警職法會停職嗎", "警職法盤查時發現通緝犯可以逮捕嗎"):
        assert len(call("search_laws", query=query, count=1)["articles"]) == 1
    rows["plain"] = []  # nothing is close enough: the question is off topic
    assert ask("警職法和今天的天氣") == ([], False)


def test_a_fallback_quiz_cites_a_paper_it_really_found(app, call, monkeypatch):
    papers = [{"year": 107, "category": "交通學系交通組", "subject": "警察法規", "number": 1},
              {"year": 110, "category": "行政警察", "subject": "警察法規", "number": 1}]
    app.retriever.questions = [_question(1, appears_in=papers)]
    for year, dropped, expected in ((116, "years", "行政警察"), (107, "categories", "交通學系交通組")):
        def search(query, **kwargs):
            return [] if kwargs.get("years") and kwargs.get("categories") or (
                dropped == "years" and kwargs.get("years")) else app.retriever.questions
        monkeypatch.setattr(app.retriever, "search", search)
        quiz = call("make_quiz", topic="警職法", count=1, years=[year], categories=["行政警察"])
        assert quiz["questions"][0]["appears_in"]["category"] == expected


def test_essay_questions_do_not_link_an_answer_key(app, call):
    paper = {"year": 114, "category": "行政警察", "subject": "警察法規", "number": "一"}
    url = "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t={}&code=114060&c=501&s=0908&q=1"
    app.retriever.questions = [_question(1, type=kind, appears_in=[paper], citations=[
        {**paper, "question_pdf_url": url.format("Q"), "answer_pdf_url": url.format("S")}]) for kind in ("essay", "choice")]
    essay, choice = call("search_exam_questions", query="臨檢")["questions"]
    assert "試題 PDF" in essay["source"] and "答案 PDF" not in essay["source"] and "答案 PDF" in choice["source"]
    assert "official_answer" not in essay


def test_the_count_argument_beats_a_count_in_the_topic(call):
    assert len(call("make_quiz", topic="7題 警職法", count=2)["questions"]) == 2


def test_any_of_several_official_answers_is_right(app, call):
    app.retriever.questions[0].update(answer=None, answer_raw="A或C", answer_status="other")
    for answer, score in (("A", 1), ("C", 1), ("B", 0)):
        graded = call("grade_quiz", answers=[{"question_id": f"{1:016x}", "answer": answer}])
        assert graded["score"] == score and graded["results"][0]["official_answer"] == "A或C"


def test_missing_articles_and_unknown_laws_are_explained(call):
    law = call("get_law_articles", law_name="個資法", articles=["6", "第27條", "9之1"])
    assert [row["article_no"] for row in law["articles"]] == ["第6條"]
    assert "目前仍然有效" in law["missing"][0] and law["missing"][1].startswith("第9-1條：資料庫沒有這一條")
    with pytest.raises(ValueError, match="沒有「火星法」.*警察職權行使法"):
        call("get_law_articles", law_name="火星法")
    with pytest.raises(ValueError, match="看不懂條號"):
        call("get_law_articles", law_name="警職法", articles=["abc"])


def test_frequency_lists_distinct_examples(call):
    stats = call("article_frequency", law_name="警職法")
    assert stats["years"] == "全部" and stats["articles"][0]["count"] == 3
    assert stats["articles"][0]["examples"] == ["a", "b"]


def test_wrong_answers_name_their_statutes(app):
    linked = _question(1, articles=[{"law_name": "警察職權行使法", "article_no": "第2條", "method": "vector"},
                                    {"law_name": "個人資料保護法", "article_no": "第6條", "method": "explicit"}])
    named, other = _question(2, stem="依警察職權行使法規定,何者正確?"), _question(3)
    data = app._wrong_answer_data([(1, "A", linked), (2, "A", named), (3, "A", other)])
    assert [row["laws"] for row in data] == [["個人資料保護法", "警察職權行使法"], ["警察職權行使法"], []]
    names = app.executor.submit(app._essay_law_names).result()
    for stem, options, laws in (
            ("國民法官參與審判", {}, []), ("人民法院", {}, []), ("下列警察法規何者正確", {}, []), ("入出國及移民法之規定", {}, ["入出國及移民法"]), ("依警察法規定", {}, ["警察法"]),
            ("依民法規定", {}, ["民法"]), ("何者為依據?", {"A": "警察法", "B": "警械使用條例"}, []),
            ("何者正確?", {"A": "依警械使用條例", "B": "無"}, ["警械使用條例"])):
        assert app._question_laws(_question(1, stem=stem, options=options), names) == laws, stem


def test_a_review_answered_in_two_messages_reports_only_what_was_answered(app, monkeypatch):
    monkeypatch.setattr(app, "chat_enabled", lambda: False)
    monkeypatch.setattr(app, "_explain_quiz", lambda *_args: "")
    ids = [f"{number:016x}" for number in (1, 2, 3)]
    history = [{"role": "user", "content": "再考一次：" + ",".join(ids)}, {"role": "assistant", "content": "題目"}]

    def grade(message):
        replies = list(app.chat(message, history))[-1][0]
        return [json.loads(item["content"]) for item in replies[-2:]]
    wrong, answered = grade("1.B 2.A")
    assert [row["question_id"] for row in wrong] == [ids[1]] and answered == ids[:2]
    wrong, answered = grade("3.B")
    assert wrong == [] and answered == [ids[2]]
    history[0]["content"] = "考我3題警察職權行使法"
    replies = list(app.chat("1.B", history))[-1][0]
    assert json.loads(replies[-1]["content"]) == []


def test_the_endpoint_speaks_mcp_and_marks_every_tool_read_only(app):
    pytest.importorskip("mcp")
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    module = _load("exam_mcp_http", ROOT / "space/exam_mcp.py")
    client = TestClient(Starlette(routes=module.routes(app)))
    headers = {"Accept": "application/json, text/event-stream"}

    def rpc(method, params=None, path=module.PATH):
        response = client.post(path, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                            "params": params or {}})
        assert response.status_code == 200, response.text
        return response.json()["result"]

    start = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}})
    assert start["serverInfo"]["name"] == "police-exam-archive" and "make_quiz" in start["instructions"]
    tools = rpc("tools/list", path=module.PATH + "/")["tools"]
    assert {tool["name"] for tool in tools} == set(module.TOOLS)
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools)
    found = rpc("tools/call", {"name": "search_laws", "arguments": {"query": "異議"}})
    assert json.loads(found["content"][0]["text"])["articles"][0]["article_no"] == "第29條"
    assert app.retriever.threads == {app.executor.submit(threading.get_ident).result()}
    assert rpc("tools/call", {"name": "search_laws", "arguments": {"query": "x", "db": "y"}})["isError"]
    found = rpc("tools/call", {"name": "search_exam_questions", "arguments": {"query": "x", "count": 2.0, "years": [114.0]}})
    assert len(json.loads(found["content"][0]["text"])["questions"]) == 2
    assert type(app.retriever.calls[-1][1]["k"]) is int
    assert rpc("tools/call", {"name": "search_laws", "arguments": {"query": "x", "count": 2.5}})["isError"]
    app.retriever.search_laws = lambda *_args, **_kwargs: 1 / 0
    failed = rpc("tools/call", {"name": "search_laws", "arguments": {"query": "異議"}})
    assert failed["isError"] and failed["content"][0]["text"] == "查詢失敗，請稍後再試。"
    assert client.get(module.PATH).status_code == 405


def test_the_site_starts_without_the_mcp_package(app, monkeypatch, capsys):
    monkeypatch.setitem(app.sys.modules, "mcp", None)
    assert app._mcp_routes() == []
    assert "MCP endpoint disabled" in capsys.readouterr().err
