import importlib.util
import json
import re
from pathlib import Path
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest


@pytest.fixture
def app(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root))
    spec = importlib.util.spec_from_file_location("rag_space_app", root / "space/app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    module.executor.shutdown(wait=True)


def test_search_keeps_sqlite_work_on_one_thread_and_renders_pdf(app, monkeypatch, tmp_path):
    calls = []
    class FakeRetriever:
        def __init__(self, db, *, device):
            self.meta = {"model": "BAAI/bge-m3"}
            calls.append(("init", threading.get_ident(), device))
        def _load_vectors(self):
            calls.append(("load", threading.get_ident()))
        def search(self, query, **kwargs):
            calls.append(("search", threading.get_ident(), query, kwargs))
            return [{"rank": 1, "question_id": "x", "type": "choice", "stem": "<script>警察題目</script>" + "甲" * 130,
                     "passage": "題組文章", "options": {"A": "第一選項", "B": "第二選項"},
                     "citations": [{"path": "a", "category": "行政警察", "year": 115,
                                    "subject": "警察法規", "number": 3,
                                    "question_pdf_url": "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=Q&code=115060"}]}]
        def close(self):
            calls.append(("close", threading.get_ident()))
    monkeypatch.setattr(app, "Retriever", FakeRetriever)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda n: None))
    app.executor.submit(app.initialize, tmp_path / "index.sqlite").result()
    result = app.search("警察查證身分")
    assert "行政警察／115年／警察法規／第3題" in result
    assert "年度：民國115年" in result
    assert "此為民國115年試題，法規可能已修正，請以現行條文為準" in result
    assert "[開啟考選部原始試題](https://wwwq.moex.gov.tw/" in result
    assert "&lt;script&gt;" in result and "<script>" not in result
    assert "甲" * 130 in result and "題組文章" in result and "(A) 第一選項" in result
    assert len({entry[1] for entry in calls}) == 1
    assert calls[-1][3]["k"] == 5 and calls[-1][3]["mode"] == "hybrid"
    assert app.search("  ") == "請輸入問題。"
    assert app.search("字" * 2001) == "問題請勿超過 2,000 字。"


def test_render_does_not_show_cli_only_hints(app):
    item = {"rank": 1, "question_id": "x", "type": "essay", "stem": "題目",
            "low_confidence": True,
            "answer_conflicts": [{"value": "A"}, {"value": "B"}],
            "citations": [{"path": str(i), "category": "甲", "year": 115,
                           "subject": "科目", "number": i, "question_pdf_url": None}
                          for i in range(4)]}
    rendered = app.render([item])
    assert rendered.startswith("找不到高度相關的考題，以下結果僅供參考")
    assert "原始答案存在歧異" in rendered and "另有 1 筆出處" in rendered
    assert "--json" not in rendered and "answer_conflicts" not in rendered
    assert "1. 申論題" in rendered and "[essay]" not in rendered
    numbered = app._render_questions([dict(item, question_id="55bf5ca605670681", type="choice")],
                                     include_numbers=True)
    assert "[題1]  \n選擇題" in numbered and "55bf5ca605670681" not in numbered


def test_law_rendering_truncates_content_and_rejects_non_official_links(app):
    law = {
        "law_name": "測試法", "article_no": "第6條", "law_modified_date": "20251006",
        "content": "法條內容" * 80,
        "url": "https://law.moj.gov.tw.attacker.example/fake",
    }
    rendered = app.render_laws([law])
    assert "民國114年10月6日" in rendered and "內容已截斷" in rendered
    assert "attacker.example" not in rendered and "全國法規資料庫" not in rendered


def test_run_search_puts_low_confidence_notice_before_other_output(app):
    result = {"rank": 1, "question_id": "x", "type": "essay", "stem": "題目",
              "low_confidence": True, "citations": []}
    app.retriever = SimpleNamespace(meta={"embedding_text_version": 2},
                                    search=lambda *args, **kwargs: [result])
    app.mode, app.options = "hybrid", {}

    assert app.run_search("完全無關").startswith("找不到高度相關的考題，以下結果僅供參考")


def test_dataset_download_never_uses_implicit_account(app, monkeypatch, tmp_path):
    calls = []
    def download(repo, filename, **kwargs):
        calls.append((repo, filename, kwargs))
        return str(tmp_path / filename)
    monkeypatch.delenv("RAG_INDEX_PATH", raising=False)
    monkeypatch.setenv("HF_DATASET_REPO", "owner/dataset")
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    assert app.index_path() == tmp_path / "index-bge-m3.sqlite"
    assert calls[0][2]["repo_type"] == "dataset" and calls[0][2]["token"] is False


def test_dataset_download_retries_a_transient_failure(app, monkeypatch, tmp_path):
    attempts, sleeps = [], []
    def download(repo, filename, **kwargs):
        attempts.append(filename)
        if len(attempts) < 3:
            raise OSError("missing the 'X-Repo-Commit' header")
        return str(tmp_path / filename)
    monkeypatch.delenv("RAG_INDEX_PATH", raising=False)
    monkeypatch.setenv("HF_DATASET_REPO", "owner/dataset")
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    monkeypatch.setattr(app.time, "sleep", sleeps.append)
    assert app.index_path() == tmp_path / "index-bge-m3.sqlite"
    assert len(attempts) == 3 and sleeps == [15, 30]


def test_dataset_download_gives_up_after_six_tries(app, monkeypatch):
    def download(repo, filename, **kwargs):
        raise OSError("down")
    monkeypatch.delenv("RAG_INDEX_PATH", raising=False)
    monkeypatch.setenv("HF_DATASET_REPO", "owner/dataset")
    monkeypatch.setitem(sys.modules, "huggingface_hub", SimpleNamespace(hf_hub_download=download))
    monkeypatch.setattr(app.time, "sleep", lambda seconds: None)
    with pytest.raises(OSError, match="down"):
        app.index_path()


def test_zero_gpu_space_registers_marker_without_using_gpu(monkeypatch):
    registered = []

    def gpu(*, duration):
        registered.append(duration)

        def decorate(function):
            def forbidden(*args, **kwargs):
                raise AssertionError("CPU search must not request GPU")
            return forbidden
        return decorate

    monkeypatch.setenv("SPACES_ZERO_GPU", "1")
    monkeypatch.setitem(sys.modules, "spaces", SimpleNamespace(GPU=gpu))
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("rag_zero_space_app", root / "space/app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.retriever = SimpleNamespace(search=lambda *args, **kwargs: [])
    module.mode, module.options = "hybrid", {}
    try:
        assert "查無符合題目" in module.search("警察")
        assert registered == [1]
    finally:
        module.executor.shutdown(wait=True)


def test_frontend_iframe_uses_relative_gradio_file_url(app, tmp_path):
    html = app._frontend_html(tmp_path / "web" / "dist")
    src = html.split('src="', 1)[1].split('"', 1)[0]
    assert not src.startswith(("/", "http"))
    assert src.endswith("/index.html")
    assert "gradio_api/file=" in src


@pytest.mark.parametrize("enabled", [True, False])
def test_frontend_iframe_flags_essay_only_when_enabled(app, tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(app, "essay_enabled", lambda: enabled)
    src = app._frontend_html(tmp_path / "web" / "dist").split('src="', 1)[1].split('"', 1)[0]
    assert src.endswith("/index.html?essay=1" if enabled else "/index.html")


@pytest.mark.parametrize("has_build", [True, False])
def test_package_space_copies_frontend_build_only_when_present(
        monkeypatch, tmp_path, has_build):
    from scripts.rag import package_space

    root = tmp_path / "repo"
    dist = root / "space" / "web" / "dist"
    if has_build:
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<html>測試</html>", encoding="utf-8")
    output = tmp_path / "out"
    output.mkdir()
    monkeypatch.setattr(package_space, "ROOT", root)

    assert package_space._copy_frontend(output) is has_build
    if has_build:
        assert (output / "web" / "dist" / "index.html").read_text(
            encoding="utf-8") == "<html>測試</html>"
    else:
        assert not (output / "web").exists()


def test_space_package_is_self_contained_and_does_not_overwrite(tmp_path):
    root = Path(__file__).resolve().parents[1]
    target = tmp_path / "space"
    command = [sys.executable, str(root / "scripts/rag/package_space.py"), "--out", str(target)]
    assert subprocess.run(command, capture_output=True).returncode == 0
    assert all((target / name).is_file() for name in (
        "app.py", "exam_mcp.py", "README.md", "requirements.txt", "scripts/rag/query.py", "scripts/rag/answer.py",
        "scripts/rag/retrieval.py", "scripts/rag/model_identity.py", "scripts/rag/build_corpus.py", "rag/bench_report.json",
        "rag/abbreviations.json", "rag/simplified_chars.json", "rag/law_status.json"))
    isolated = subprocess.run([sys.executable, "-I", "-c", """
import pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root))
import app
from scripts.rag import retrieval, model_identity
assert pathlib.Path(retrieval.__file__).resolve().is_relative_to(root)
assert pathlib.Path(model_identity.__file__).resolve().is_relative_to(root)
app.executor.shutdown(wait=True)
""", str(target)], cwd=target, capture_output=True, text=True)
    assert isolated.returncode == 0, isolated.stdout + isolated.stderr
    before = (target / "app.py").read_bytes()
    assert subprocess.run(command, capture_output=True).returncode != 0
    assert (target / "app.py").read_bytes() == before
    assert not (target / "essay-mcp").exists()
    assert not (target / "packages.txt").exists()


@pytest.mark.parametrize(("text", "expected"), [
    ("1.A 2.C", {1: "A", 2: "C"}),
    ("1A 2C", {1: "A", 2: "C"}),
    ("1:A，2:C", {1: "A", 2: "C"}),
    ("1-A", {1: "A"}),
    ("１．ａ ２：Ｃ", {1: "A", 2: "C"}),
    ("ACB", {1: "A", 2: "C", 3: "B"}),
    ("A C B", {1: "A", 2: "C", 3: "B"}),
    ("1.A是什麼意思", None),
    ("ABC 是什麼", None),
    ("解釋一下第1題", None),
])
def test_parse_quiz_answers(app, text, expected):
    assert app._parse_quiz_answers(text) == expected


def test_quiz_program_searches_choices_and_never_calls_ai(app, monkeypatch):
    calls = []
    essay = {"type": "essay", "stem": "essay"}
    choices = [{"type": "choice", "stem": str(i), "options": {"A": "甲"}}
               for i in range(2)]

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append((query, kwargs))
            return [essay, *choices]

    app.retriever, app.mode, app.options = FakeRetriever(), "hybrid", {}
    app.law_k = 0
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: pytest.fail("AI called"))
    response = list(app.chat("考我2題警察職權行使法", []))[-1][0][-1]["content"]
    assert "第 1 題" in response and "只找到 2 題" not in response
    assert "題幹：0" in response and "(A) 甲" in response
    assert "正確答案" not in response and "考選部" not in response
    assert calls[0][1]["question_types"] == {"choice"}
    assert calls[0][1]["k"] == 40


def _quiz_result(answer, *, status="normal", values=None, number=1):
    q_url = f"https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=Q&code={number}"
    a_url = f"https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=M&code={number}"
    return {"type": "choice", "question_id": f"{number:016x}",
            "stem": f"題目{number}", "answer": answer,
            "answer_status": status, "answer_values": values or [],
            "citations": [{"year": 115, "category": "行政警察", "subject": "警察法規",
                           "number": number, "question_pdf_url": q_url, "answer_pdf_url": a_url}]}


def test_quiz_grades_normal_multiple_free_and_unanswered(app):
    results = [_quiz_result("A", number=1),
               _quiz_result("A", status="multiple", values=["A", "B"], number=2),
               _quiz_result(None, status="free", number=3),
               _quiz_result("D", number=4)]
    score, report, incorrect = app._grade_quiz(results, {1: "C", 2: "B", 3: "D"})
    assert score == 2
    assert "第 1 題：你的答案 C，正確答案 A ✗" in report
    assert "第 2 題：你的答案 B，正確答案 A或B ✓" in report
    assert "第 3 題：你的答案 D，正確答案 送分 ✓（送分）" in report
    assert "第 4 題：你的答案 未作答，正確答案 D ✗（未作答）" in report
    assert "民國115" not in report and "115／行政警察／警察法規／第 1 題" in report
    assert "[考選部試題 PDF](https://wwwq.moex.gov.tw/" in report
    assert "[考選部答案 PDF](https://wwwq.moex.gov.tw/" in report
    assert [item[0] for item in incorrect] == [1, 4]
    assert app._grade_quiz([], {})[1] == "這次沒有檢索到可計分的題目，請重新出題。"


@pytest.mark.parametrize("item", [
    ({"answer_conflicts": [{"value": "A"}, {"value": "C"}]}, "A、C"),
    ({"question_numbers": [{"archive_number": 1, "official_number": 2}]}, "A"),
])
def test_uncertain_official_answers_are_flagged_while_still_graded(app, item):
    item, candidates = item
    question = {**_quiz_result("A"), **item}
    score, report, _ = app._grade_quiz([question], {1: "A"})
    assert score == 1
    assert "（答案待核實）" in report
    assert f"候選答案：{candidates}" in report
    assert "1 題答案待核實" in report


def test_unknown_confidence_alone_is_not_flagged(app):
    # every indexed question has answer_confidence "unknown"; flagging it marked all answers as uncertain
    score, report, _ = app._grade_quiz([{**_quiz_result("A"), "answer_confidence": "unknown"}], {1: "A"})
    assert score == 1 and "待核實" not in report


def test_quiz_grade_splits_multiple_answers_like_display(app):
    question = _quiz_result("A或B", status="multiple")
    assert app._quiz_answer_text(question) == "A或B"
    assert app._grade_quiz([question], {1: "B"})[0] == 1


@pytest.mark.parametrize("message", [
    "請參考我國憲法，警察能否搜索？", "請思考我國憲法的規定", "報考我國警察考試要準備什麼？",
])
def test_common_words_containing_kao_wo_do_not_trigger_quiz(app, message):
    assert not app._QUIZ.search(message)


def test_quiz_request_words_and_count_are_removed_from_search_topic(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append((query, kwargs))
            return [{"question_id": "x", "type": "choice"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    app._search_data("給我3題警察職權行使法", choice_only=True)
    assert calls[0][0] == "警察職權行使法"


@pytest.mark.parametrize("form", [
    "考我5題{}", "出5題{}的選擇題考我", "出5題{}選擇題考我", "{}出5題選擇題考我", "給我5題{}的練習題",
    "出5題{}的考古題考我", "來5題{}的模擬題", "{}給我5題", "來幾題{}選擇題考我", "我想練習{}，出5題選擇題",
    "出5題{}模擬考題考我", "幫我出5題{}的選擇題", "出5題{}考試題考我", "用{}出5題選擇題考我", "考我{}的選擇題",
    "請幫我出5題{}相關的選擇題", "出5題有關{}的題目給我練習", "考考我{}", "出十題測驗題，主題是{}",
    "考我５題{}，先不要給答案", "可以考我5題{}嗎？", "可以幫我出5題{}的選擇題嗎？", "我想考{}，出5題",
    "出5道{}的題目，不要給我答案", "從{}出5題考我",
])
@pytest.mark.parametrize("topic", [
    "刑事訴訟法", "偵查", "比例原則、信賴保護",
    # these start or end with a character that a request also uses
    "出境管制", "來臺探親", "想像競合", "請求權時效", "要件事實", "集會範圍",
])
def test_quiz_topic_survives_every_way_of_asking(app, form, topic):
    # live: 「出5題刑事訴訟法的選擇題考我」 searched 刑事訴訟法的選擇題 and returned English cloze questions
    assert app._quiz_topic(form.format(topic)) == topic


@pytest.mark.parametrize("message", ["考我", "出5題選擇題考我", "給我5題練習", "出題考我", "再考我5題", "先不要公布答案",
                                     "隨便考我5題", "隨機出5題考我", "你可以考我嗎", "繼續考我", "換5題考我"])
def test_quiz_without_any_topic_asks_for_one_instead_of_searching(app, monkeypatch, message):
    class NoSearch:
        def search(self, *args, **kwargs):
            pytest.fail("a request with no topic must not search")

    app.retriever, app.mode, app.options, app.law_k = NoSearch(), "hybrid", {}, 0
    reply = list(app.chat(message, []))[-1][0][-1]["content"]
    assert reply == app._QUIZ_NO_TOPIC
    # answering a quiz that was never shown scores nothing
    history = [{"role": "user", "content": message}, {"role": "assistant", "content": reply}]
    assert "沒有檢索到可計分的題目" in "".join(
        item["content"] for item in list(app.chat("1.A", history))[-1][0][-2:])


@pytest.mark.parametrize("track", ["警察特考", "移民特考", "國考", "高考"])
def test_quiz_topic_keeps_the_exam_name_whole(app, track):
    assert app._quiz_topic(f"考我5題{track}試題") == track


@pytest.mark.parametrize("follow_up, searched", [
    # answers and retry ids name no topic: 「再出3題」 searched "1.A 2.B" and returned English questions
    ("再出3題", "刑事訴訟法"), ("再考我一次", "刑事訴訟法"), ("隨便再考我5題", "刑事訴訟法"),
    # a follow-up that names its own subject searches that one alone
    ("再考我5題警察職權行使法", "警察職權行使法"), ("換警察職權行使法考我5題", "警察職權行使法"),
    ("那改考警察職權行使法，出5題", "警察職權行使法"),
])
def test_quiz_follow_up_after_answers_searches_the_right_topic(app, monkeypatch, follow_up, searched):
    queries = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            queries.append(query)
            return [_quiz_result("A")]

    app.retriever, app.mode, app.options, app.law_k = FakeRetriever(), "hybrid", {}, 0
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "disabled"})
    history = [{"role": "user", "content": "考我5題刑事訴訟法"}, {"role": "assistant", "content": "題目"},
               {"role": "user", "content": "1.A 2.B 3.C 4.D 5.A"}, {"role": "assistant", "content": "得分"},
               {"role": "user", "content": "再考一次：0123456789abcdef"}, {"role": "assistant", "content": "題目"}]
    quiz = list(app.chat(follow_up, history))[-1][0][-1]["content"]
    assert queries == [searched]
    # grading must find the very same questions
    list(app.chat("1.A", [*history, {"role": "user", "content": follow_up}, {"role": "assistant", "content": quiz}]))
    assert queries == [searched, searched]


def _finished_job(app, job_id):
    for _ in range(200):
        job = app.chat_job(job_id)
        if job["status"] != "running":
            return job
        time.sleep(0.01)
    pytest.fail("job never finished")


def test_chat_job_keeps_the_answer_when_nobody_is_listening(app, monkeypatch):
    # live risk: the phone locks, Gradio closes the stream, and a finished essay was thrown away
    first, release, runs = "a" * 32, threading.Event(), []

    def fake_chat(message, history, fresh):
        runs.append((message, fresh))
        turn = [*history, {"role": "user", "content": message}]
        yield [*turn, {"role": "assistant", "content": "初稿"}], ""
        release.wait(5)
        yield [*turn, {"role": "assistant", "content": "定稿"},
               {"role": "assistant", "metadata": {"title": "__essay_payload__"}, "content": "{}"}], ""

    monkeypatch.setattr(app, "chat", fake_chat)
    history = [{"role": "user", "content": "舊問題"}, {"role": "assistant", "content": "舊回答"}]
    started = [app.chat_job(first, "申論題：甲", history, True) for _ in range(3)]  # a resent first request
    assert {job["status"] for job in started} == {"running"}
    for _ in range(200):
        job = app.chat_job(first)
        if job["messages"]:
            break
        time.sleep(0.01)
    assert [item["content"] for item in job["messages"]] == ["申論題：甲", "初稿"]  # earlier turns are not echoed
    release.set()
    done = _finished_job(app, first)
    assert done["status"] == "done" and [item["content"] for item in done["messages"]] == ["申論題：甲", "定稿", "{}"]
    assert runs == [("申論題：甲", True)]


def test_chat_job_reports_unknown_and_failed_jobs_without_running_anything(app, monkeypatch, capsys):
    monkeypatch.setattr(app, "chat", lambda *a: pytest.fail("must not run"))
    for job_id in ("b" * 32, "b" * 31, "B" * 32, "b" * 32 + "\n", None, 5, "job"):
        assert app.chat_job(job_id) == {"status": "unknown", "messages": []}
    assert app.chat_job("短", "問題", [], False)["status"] == "unknown"

    def broken(*args):
        raise RuntimeError("機密內容")
        yield

    monkeypatch.setattr(app, "chat", broken)
    app.chat_job("c" * 32, "問題", None, False)
    assert _finished_job(app, "c" * 32) == {"status": "error", "messages": []}
    assert "RuntimeError" in (logged := capsys.readouterr().err) and "機密內容" not in logged
    monkeypatch.setattr(app, "_ANSWER_CACHE_SECONDS", -1)
    app._store_job("d" * 32, "done", [])
    assert app.chat_job("d" * 32)["status"] == "unknown"  # expired


def test_other_turns_never_push_out_a_running_job(app, monkeypatch):
    monkeypatch.setattr(app, "_JOBS_MAX", 2)
    app._store_job("a" * 32, "running", [])
    for number in range(5):
        app._store_job(f"{number:032x}", "done", [])
        app._store_answer(str(number), {"status": "ok"})
    assert app.chat_job("a" * 32)["status"] == "running"
    assert len(app._jobs) == 2 and app.chat_job(f"{4:032x}")["status"] == "done"


def test_an_article_follow_up_reads_the_index_from_its_own_thread(app, monkeypatch):
    # live: 「那第7條呢」 after any earlier question always failed: chat() read SQLite off the thread that opened it
    import sqlite3

    class Indexed:
        def __init__(self):
            self.connection = sqlite3.connect(":memory:")
            self.connection.execute("CREATE TABLE law_articles (law_name TEXT)")
            self.connection.execute("INSERT INTO law_articles VALUES ('警察職權行使法')")

    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "retriever", app.executor.submit(Indexed).result())
    _run_chat(app, "那第7條呢", [{"role": "user", "content": "警察職權行使法第6條規定什麼？"},
                              {"role": "assistant", "content": "查證身分。"}])
    assert searched[0][0] == "警察職權行使法那第7條呢"


def test_many_essay_jobs_at_once_all_finish(app, monkeypatch):
    # chat() waits for _essay_runner: sharing that pool with whole turns would deadlock once it is full
    def fake_chat(message, history, fresh):
        yield [{"role": "user", "content": message},
               {"role": "assistant", "content": app._essay_runner.submit(lambda: "好").result(5)}], ""

    monkeypatch.setattr(app, "chat", fake_chat)
    ids = [f"{number:032x}" for number in range(40)]
    for job_id in ids:
        app.chat_job(job_id, "申論題：甲", [], False)
    assert {_finished_job(app, job_id)["status"] for job_id in ids} == {"done"}


def test_quiz_score_arrives_before_the_explanation(app, monkeypatch):
    # live: the score was ready at once but appeared only after the explanation, 53-61 s later
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    results = [_quiz_result("A", number=1), _quiz_result("B", number=2)]
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (results, [], 0, ""))
    explained = []
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: explained.append(1) or {
        "status": "ok", "grounded": "第 1 題：條文規定。\n第 2 題：要件不同。", "supplement": "補充理由。"})
    history = [{"role": "user", "content": "考我2題警察法規"}, {"role": "assistant", "content": "題目"}]

    turns = app.chat("1.B 2.C", history)
    first = next(turns)[0]
    assert not explained and "得分：0 / 2" in first[-2]["content"] and "正在產生錯題解析" in first[-2]["content"]
    assert first[-1]["metadata"] == {"title": "錯題資料"} and len(json.loads(first[-1]["content"])) == 2
    last = list(turns)[-1][0]
    assert "正在產生錯題解析" not in last[-2]["content"] and last[-1] == first[-1]
    assert len(last) == len(first)
    assert "第 1 題：條文規定。\n\n第 2 題：要件不同。" in last[-2]["content"]
    # uncited reasons used to be dropped; they are shown, labelled as unchecked
    assert "未經查證" in last[-2]["content"] and "補充理由。" in last[-2]["content"]


@pytest.mark.parametrize("result, expected", [
    ({"status": "error"}, "這次沒有產生錯題解析"), ({"status": "limited"}, "已達本小時上限")])
def test_quiz_says_so_when_the_explanation_is_missing(app, monkeypatch, result, expected):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: ([_quiz_result("A")], [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: result)
    history = [{"role": "user", "content": "考我1題警察法規"}, {"role": "assistant", "content": "題目"}]
    text = list(app.chat("1.B", history))[-1][0][-2]["content"]
    assert "得分：0 / 1" in text and expected in text


def test_quiz_without_topic_uses_earlier_subject(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_search_turn", lambda query, earlier=None, **kwargs:
                        (seen.append((query, earlier)) or ([], [], 0, "")))
    history = [{"role": "user", "content": "警察職權行使法第六條的查證身分要件為何？"},
               {"role": "assistant", "content": "回答"}]
    list(app.chat("考我3題", history))
    assert seen[0][1] and "警察職權行使法" in seen[0][1]


def test_wrong_answer_explanations_include_passage_and_original_numbers(app, monkeypatch):
    results = [_quiz_result("A", number=1),
               {**_quiz_result("B", number=2), "passage": "判斷本題所需文章"}]
    calls = []
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (results, [], 0, ""))

    def explain(query, got_results, laws, **kwargs):
        calls.append((query, got_results))
        return {"status": "ok", "grounded": "[題2] 解析"}

    monkeypatch.setattr(app, "_cached_chat_answer", explain)
    history = [{"role": "user", "content": "考我2題警察法規"},
               {"role": "assistant", "content": "題目"}]
    text = list(app.chat("1.A 2.C", history))[-1][0][-2]["content"]
    assert len(calls[0][1]) == 1
    assert "判斷本題所需文章" in calls[0][1][0]["stem"]
    assert calls[0][1][0]["low_confidence"] is False
    assert "使用者在第 2 題" in calls[0][0]
    assert "第 2 題 解析" in text and "[題2]" not in text


def test_wrong_answer_explanations_cap_items_and_retain_low_confidence(app, monkeypatch):
    results = [{**_quiz_result("A", number=i), "low_confidence": i == 1} for i in range(1, 13)]
    calls = []
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (results, [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer",
                        lambda query, rows, laws, **kw: calls.append((query, rows)) or {"status": "disabled"})
    history = [{"role": "user", "content": "考我12題警察法規"},
               {"role": "assistant", "content": "題目"}]
    text = list(app.chat(" ".join(f"{i}.B" for i in range(1, 13)), history))[-1][0][-2]["content"]
    assert len(calls[0][1]) == 10
    assert calls[0][1][0]["low_confidence"] is False
    assert "只解析前 10 題" in text


def test_quiz_citations_keep_header_source_first_and_limit_groups(app):
    citations = [{"year": 115, "category": f"類科{i}", "subject": "警察法規", "number": i}
                 for i in range(1, 5)]
    question = {**_quiz_result("A"), "appears_in": citations, "citations": citations}
    report = app._grade_quiz([question], {1: "A"})[1]
    assert "115／類科1／警察法規／第 1 題" in report
    assert report.count("警察法規／第") == 1
    assert "另有 3 筆出處" in report


def test_quiz_answer_pdf_prefers_same_group_over_item_fallback(app):
    question = _quiz_result("A")
    group_s = "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=S&code=109070&c=507&s=1004&q=1"
    unrelated_m = "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=M&code=109070&c=501&s=1004&q=1"
    question["citations"] = [{**question["citations"][0], "answer_pdf_url": group_s,
                              "question_pdf_url": "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=Q&code=109070&c=507&s=1004&q=1"}]
    question["answer_source_urls"] = [unrelated_m]
    rendered = app._quiz_citations(question)
    assert group_s in rendered
    assert unrelated_m not in rendered


def test_hybrid_confidence_is_calculated_from_question_type_filtered_vectors(app, monkeypatch):
    import retrieval

    instance = object.__new__(retrieval.Retriever)
    class Cursor:
        def fetchone(self):
            return ('{"question_id":"choice","type":"choice","stem":"選擇題","appears_in":[],"sources":[]}',)
        def __iter__(self):
            return iter([("choice", '{"type":"choice"}')])
    class NoTable:
        def fetchone(self):
            return None
    class Connection:
        def execute(self, sql, *args):
            # an index without the question_articles table
            return NoTable() if "sqlite_master" in sql else Cursor()
    instance.connection = Connection()
    monkeypatch.setattr(retrieval, "keyword_search", lambda *a: [("essay", 1.0)])
    monkeypatch.setattr(retrieval, "phrase_ids", lambda *a: {"essay"})
    instance.vector_search = lambda *a: [("essay", 0.95), ("choice", 0.2)]
    results = instance._search_snapshot(
        "警察法", k=1, mode="hybrid", keyword_weight=1, vector_weight=1, rrf_k=60,
        phrase_priority=True, expand_abbreviations=False, candidates=50,
        min_vector_score=0.555, reranker=None, question_types={"choice"})
    assert results[0]["top1_vector_score"] == 0.2
    assert results[0]["keyword_phrase_hit"] is False
    assert results[0]["low_confidence"] is True


def test_quiz_mentions_only_a_real_shortage(app):
    text = app._render_quiz_questions([_quiz_result("A", number=1)], requested=3)
    assert "只找到 1 題符合條件的選擇題" in text


def test_quiz_grade_appends_machine_readable_wrong_answer_metadata(app, monkeypatch):
    question = {**_quiz_result("A"), "stem": "題幹 " * 70}
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: ([question], [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "disabled"})
    history = [{"role": "user", "content": "考我1題警察法規"},
               {"role": "assistant", "content": "題目"}]

    messages = list(app.chat("1.B", history))[-1][0]

    assert "得分：0 / 1" in messages[-2]["content"]
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["metadata"] == {"title": "錯題資料"}
    data = json.loads(messages[-1]["content"])
    assert data == [{"question_id": "0000000000000001", "year": 115,
                     "category": "行政警察", "subject": "警察法規", "number": 1,
                     "stem": ("題幹 " * 60).strip()[:120], "laws": []}]


def test_retry_quiz_reads_ids_directly_grades_and_skips_missing_ids(app, monkeypatch):
    question = _quiz_result("A")
    calls = []

    class FakeRetriever:
        def get_by_ids(self, identifiers, *, question_types):
            calls.append((identifiers, question_types))
            return [question] if question["question_id"] in identifiers else []

    app.retriever = FakeRetriever()
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: pytest.fail("retry must not search"))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "disabled"})
    missing_id = "ffffffffffffffff"
    command = f"再考一次：{question['question_id']},{missing_id}"
    asked = list(app.chat(command, []))[-1][0]
    assert "題幹：題目1" in asked[-2]["content"]
    assert missing_id in asked[-2]["content"] and "已略過" in asked[-2]["content"]
    assert asked[-1]["metadata"] == {"title": "再考題目"}
    assert json.loads(asked[-1]["content"]) == [question["question_id"]]
    assert calls == [([question["question_id"], missing_id], {"choice"})]

    history = [{"role": "user", "content": command}, asked[-1]]
    graded = list(app.chat("1.B", history))[-1][0]
    assert "得分：0 / 1" in graded[-3]["content"]
    assert "未找到或非選擇題，已略過：" + missing_id in graded[-3]["content"]
    assert graded[-2]["metadata"] == {"title": "錯題資料"}
    assert json.loads(graded[-2]["content"])[0]["question_id"] == question["question_id"]
    # grading a retry names the retried questions, so the frontend can drop the ones answered right
    assert graded[-1]["metadata"] == {"title": "再考題目"}
    assert json.loads(graded[-1]["content"]) == [question["question_id"]]
    assert calls[-1] == ([question["question_id"], missing_id], {"choice"})
    right = list(app.chat("1.A", history))[-1][0]
    assert json.loads(right[-2]["content"]) == [] and json.loads(right[-1]["content"]) == [question["question_id"]]


def test_quiz_replay_is_identical_and_only_wrong_answers_call_ai(app, monkeypatch):
    results = [_quiz_result("A", number=1), _quiz_result("B", number=2)]
    searches, generations = [], []

    class FakeRetriever:
        def search(self, query, **kwargs):
            searches.append((query, kwargs))
            return results

    app.retriever, app.mode, app.options, app.law_k = FakeRetriever(), "keyword", {}, 0

    def explain(query, got_results, laws, **kwargs):
        generations.append((query, got_results, kwargs))
        return {"status": "ok", "grounded": "第 2 題解釋。[題1]"}

    monkeypatch.setattr(app, "_cached_chat_answer", explain)
    quiz = "考我2題警察職權行使法"
    asked = list(app.chat(quiz, []))[-1][0][-1]["content"]
    assert "正確答案" not in asked
    history = [{"role": "user", "content": quiz}, {"role": "assistant", "content": asked}]
    graded = list(app.chat("1.A 2.C", history))[-1][0][-2]["content"]
    assert searches[0] == searches[1]
    assert searches[0][0] == "警察職權行使法"
    assert searches[0][1]["k"] == 40 and searches[0][1]["question_types"] == {"choice"}
    assert "得分：1 / 2" in graded and "錯題解析：" in graded
    assert "第 2 題解釋。" in graded and "[題1]" not in graded and "第 1 題" not in graded.split("錯題解析：")[1]
    assert len(generations) == 1 and len(generations[0][1]) == 1
    assert generations[0][1][0]["low_confidence"] is False
    assert generations[0][1][0]["stem"].startswith("原測驗第 2 題；")
    assert "第 2 題選了 C、正確答案 B" in generations[0][0]
    assert "為什麼 B 正確、C 錯在哪" in generations[0][0]
    assert generations[0][2]["use_cache"] is False


def _quiz_pool(app, size, on_topic):
    """A retriever whose first `on_topic` questions score above anything vector search can give alone."""
    pool = [{**_quiz_result("A", number=n), "question_id": f"{n:016x}", "stem": f"題目{n}",
             "score": 0.1 if n <= on_topic else 0.01} for n in range(1, size + 1)]

    class Pool:
        def search(self, query, *, k, **kwargs):
            return pool[:k]

    app.retriever, app.mode, app.options, app.law_k = Pool(), "hybrid", {}, 0
    return pool


def test_repeated_quizzes_draw_different_questions_and_grade_the_ones_shown(app, monkeypatch):
    _quiz_pool(app, 40, 20)
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "disabled"})
    quiz, drawn = "考我5題警察職權行使法", []
    for _ in range(6):
        asked = list(app.chat(quiz, []))[-1][0][-1]["content"]
        shown = [int(n) for n in re.findall(r"題幹：題目(\d+)", asked)]
        assert len(set(shown)) == 5 and max(shown) <= 20  # never from the ones only vector search found
        drawn.append(tuple(shown))
        history = [{"role": "user", "content": quiz}, {"role": "assistant", "content": asked}]
        graded = list(app.chat("1.B 2.B 3.B 4.B 5.B", history))[-1][0]
        assert [row["question_id"] for row in json.loads(graded[-1]["content"])] == [f"{n:016x}" for n in shown]
    assert len(set(drawn)) > 1


def test_quiz_keeps_the_best_matches_when_few_questions_are_on_topic(app):
    _quiz_pool(app, 40, 4)
    asked = list(app.chat("考我5題用槍時機", []))[-1][0][-1]["content"]
    assert re.findall(r"題幹：題目(\d+)", asked) == ["1", "2", "3", "4", "5"]


def test_quiz_given_before_random_drawing_still_grades(app, monkeypatch):
    _quiz_pool(app, 40, 20)
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "disabled"})
    history = [{"role": "user", "content": "考我3題警察職權行使法"},
               {"role": "assistant", "content": "第 1 題\n請回覆答案，例如：1.A 2.C 3.B"}]
    graded = list(app.chat("1.B 2.B 3.B", history))[-1][0]
    assert [row["question_id"] for row in json.loads(graded[-1]["content"])] == [f"{n:016x}" for n in (1, 2, 3)]


def test_wrong_answer_explanation_gets_the_linked_articles(app, monkeypatch):
    law = {"law_name": "警察職權行使法", "article_no": "第6條", "content": "內容"}
    other = {"law_name": "個人資料保護法", "article_no": "第12條", "content": "內容", "status_note": "尚未施行。"}
    links = [{"law_name": row["law_name"], "article_no": row["article_no"], "method": "explicit"} for row in (law, other)]
    results = [{**_quiz_result("A", number=1), "articles": links}, _quiz_result("B", number=2)]
    calls = []

    class Laws:
        def get_laws(self, identities):
            calls.append(identities)
            return [law, other]

    app.retriever = Laws()
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (results, [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda query, rows, laws, **k: calls.append(laws) or {
        "status": "ok", "grounded": "第 1 題：依警察職權行使法第6條[條1]，得查證身分。\n另應通知當事人[條2]。[條9]"})
    history = [{"role": "user", "content": "考我2題警察法規"}, {"role": "assistant", "content": "題目"}]
    text = list(app.chat("1.B 2.B", history))[-1][0][-2]["content"]
    assert calls == [[("警察職權行使法", "第6條"), ("個人資料保護法", "第12條")], [law, other]]
    assert "[條" not in text and "依警察職權行使法第6條，得查證身分。" in text
    assert "另應通知當事人（個人資料保護法第12條）。" in text and "注意：個人資料保護法第12條：尚未施行。" in text
    list(app.chat("1.A 2.C", history))  # question 2 has no linked article
    assert calls[-1] == []


@pytest.mark.parametrize("message, number", [
    ("第2題為什麼是B", 2), ("那第二題呢？", 2), ("[題1] 為什麼", 1), ("請解釋第１題", 1),
    ("第3題這一題為什麼是B", 3), ("第3題跟上一題差在哪", 3), ("請說明第3題", 3), ("為何第3題是B", 3), ("可以解釋第3題嗎", 3)])
@pytest.mark.parametrize("answered", [True, False])
def test_question_about_one_quiz_item_explains_that_item(app, monkeypatch, message, number, answered):
    _quiz_pool(app, 40, 20)
    asked = list(app.chat("考我3題警察職權行使法", []))[-1][0][-1]["content"]
    shown = re.findall(r"題幹：(題目\d+)", asked)
    history = [{"role": "user", "content": "考我3題警察職權行使法"}, {"role": "assistant", "content": asked}]
    if answered:
        history += [{"role": "user", "content": "1.B 2.B 3.B"}, {"role": "assistant", "content": "得分：0 / 3"}]
    calls = []
    monkeypatch.setattr(app, "_cached_chat_answer", lambda query, rows, laws, **k: calls.append((query, rows)) or {
        "status": "ok", "grounded": "解析內容[題1]"})
    text = list(app.chat(message, history))[-1][0][-1]["content"]
    assert [row["stem"] for row in calls[0][1]] == [f"原測驗第 {number} 題；{shown[number - 1]}"]
    assert text.startswith(f"第 {number} 題，考選部答案：A") and "解析內容" in text and message in calls[0][0]
    assert "沒有第 9 題，共 3 題" in list(app.chat("第9題為什麼", history))[-1][0][-1]["content"]


@pytest.mark.parametrize("message", ["第2題和第3題差在哪", "第3題：" + "甲於夜間駕車行經臨檢站，" * 8, "警察職權行使法第3條"])
def test_other_messages_after_a_quiz_are_searched_normally(app, monkeypatch, message):
    seen = []
    monkeypatch.setattr(app, "_search_turn", lambda query, *a, **k: seen.append(query) or ([], [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "ok", "grounded": "一般回答"})
    list(app.chat(message, [{"role": "user", "content": "考我3題警察法規"}, {"role": "assistant", "content": "題目"}]))
    assert seen[-1] == message


@pytest.mark.parametrize("text, number", [("第3題", 3), ("第十題", 10), ("第十二題", 12), ("第二十題", 20), ("第二十五題", 25)])
def test_quiz_item_numbers(app, text, number):
    assert app._quiz_number(app._QUIZ_ITEM.match(text)) == number


def test_quiz_item_questions_do_not_disturb_the_quiz_or_its_topic(app, monkeypatch):
    _quiz_pool(app, 40, 20)
    calls = []
    monkeypatch.setattr(app, "_cached_chat_answer", lambda query, rows, laws, **k: calls.append((query, rows)) or {
        "status": "ok", "grounded": "內容"})
    asked = list(app.chat("考我3題警察職權行使法", []))[-1][0][-1]["content"]
    shown = [int(n) for n in re.findall(r"題幹：題目(\d+)", asked)]
    history = [{"role": "user", "content": "考我3題警察職權行使法"}, {"role": "assistant", "content": asked}]
    # a hint withholds the answer, and the answers that follow are graded against the quiz, not the hint
    hint = "第3題給我提示，先不要說答案"
    text = list(app.chat(hint, history))[-1][0][-1]["content"]
    assert "答案" not in text and "正確答案 A" not in calls[-1][0] and "answer" not in calls[-1][1][0]
    history += [{"role": "user", "content": hint}, {"role": "assistant", "content": text}]
    graded = list(app.chat("1.B 2.B 3.B", history))[-1][0]
    assert [row["question_id"] for row in json.loads(graded[-1]["content"])] == [f"{n:016x}" for n in shown]
    compare = [{"role": "user", "content": "第2題和第3題差在哪"}, {"role": "assistant", "content": "內容"}]
    assert "得分：0 / 3" in list(app.chat("1.B 2.B 3.B", history + compare))[-1][0][-2]["content"]
    searched = []
    monkeypatch.setattr(app.retriever, "search", lambda query, **k: searched.append(query) or [], raising=False)
    history += [{"role": "user", "content": "第3題為什麼是B"}, {"role": "assistant", "content": "內容"}]
    list(app.chat("再出3題", history))
    list(app.chat("第3題那種再出3題警察職權行使法", history))
    assert searched[0] == "警察職權行使法" and len(searched) == 2


def test_source_number_after_a_normal_answer_is_not_a_quiz_number(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_search_turn", lambda query, *a, **k: seen.append(query) or ([], [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "ok", "grounded": "一般回答"})
    list(app.chat("[題1]為什麼", [
        {"role": "user", "content": "考我5題警察法規"}, {"role": "assistant", "content": "題目"},
        {"role": "user", "content": "第2題和第4題差在哪裡？"}, {"role": "assistant", "content": "回答"}]))
    assert seen == ["第2題和第4題差在哪裡？"]


def test_essay_names_the_status_of_the_articles_it_cites(app, monkeypatch):
    law = {"law_name": "個人資料保護法", "article_no": "第12條", "content": "內容", "status_note": "略"}
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("個人資料保護法",))
    monkeypatch.setattr(app, "retriever", SimpleNamespace(get_laws=lambda keys: []))
    essay = {"title": "題", "sections": [{"heading": "", "text": "依個人資料保護法第12條通知，並依同法第27條維護安全。"}]}
    essay["article_notes"] = app._essay_article_notes(essay, [law])
    reply = app._essay_reply(essay)
    assert "個人資料保護法第12條：上列為114年11月11日修正條文" in reply
    assert "個人資料保護法第27條：本條目前仍然有效" in reply and "查不到原文（法規名稱" not in reply
    plain = {"title": "題", "sections": [{"heading": "", "text": "依個人資料保護法第5條辦理。"}]}
    app._essay_article_notes(plain, [law])
    assert plain["law_status"] == []


def test_asking_for_an_article_whose_deletion_is_pending_says_so(app, monkeypatch):
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("個人資料保護法", "中華民國刑法"))
    assert [name for name, _ in app._unprinted_articles("個資法第27條規定什麼")] == ["個人資料保護法第27條"]
    assert [name for name, _ in app._unprinted_articles("第27條（個資法）")] == ["個人資料保護法第27條"]
    for other in ("個資法第12條與刑法第27條", "個資法施行細則第27條規定什麼", "憲法第27條與個資法的關係",
                  "個資法和資安法第27條"):
        assert app._unprinted_articles(other) == [], other


@pytest.mark.parametrize("message, hint", [
    ("第3題給我提示", True), ("第3題不要直接給我答案", True), ("第3題先不要告訴我正確答案", True),
    ("第3題先別說答案", True), ("第3題怎麼不告訴我答案", False), ("第3題答案為什麼是B", False)])
def test_hint_requests_after_a_quiz(app, message, hint):
    assert app._quiz_item(message) and bool(app._WITHHOLD_ANSWER.search(message)) == hint


def test_all_correct_skips_ai_and_ai_failure_keeps_score(app, monkeypatch):
    results = [_quiz_result("A", number=1)]
    monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (results, [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: pytest.fail("all-correct AI call"))
    history = [{"role": "user", "content": "考我1題警察法規"},
               {"role": "assistant", "content": "第 1 題 (題目)"}]
    text = list(app.chat("1.A", history))[-1][0][-2]["content"]
    assert "得分：1 / 1" in text and "恭喜" in text

    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "error"})
    text = list(app.chat("1.C", history))[-1][0][-2]["content"]
    assert "得分：0 / 1" in text and "正確答案 A" in text


def test_non_answer_message_after_quiz_uses_normal_chat_path(app, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "_search_turn", lambda query, *a, **k: (seen.append(query) or [], [], 0, ""))
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *a, **k: {"status": "ok", "grounded": "一般回答"})
    history = [{"role": "user", "content": "考我3題警察法規"},
               {"role": "assistant", "content": "題目"}]
    list(app.chat("1.A是什麼意思", history))
    assert seen[-1] == "1.A是什麼意思"


class _FakeResponse:
    def __init__(self, data=b"", status=200):
        self.data = data
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def getcode(self):
        return self.status

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]


def _essay_project(tmp_path, *, with_node_modules=False, with_index=True):
    source = tmp_path / "essay-mcp"
    (source / "dist" / "src").mkdir(parents=True)
    if with_index:
        (source / "dist" / "src" / "index.js").write_text("entry", encoding="utf-8")
    (source / "package.json").write_text("{}", encoding="utf-8")
    (source / "package-lock.json").write_text("{}", encoding="utf-8")
    if with_node_modules:
        (source / "node_modules").mkdir()
    return source


def _fake_port_socket(app, monkeypatch, port=43210):
    class Listener:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def bind(self, address):
            assert address == ("127.0.0.1", 0)

        def getsockname(self):
            return ("127.0.0.1", port)

    monkeypatch.setattr(app.socket, "socket", lambda: Listener())


def _fake_tempdir(app, monkeypatch, work):
    def make_work(prefix):
        work.mkdir()
        return str(work)

    monkeypatch.setattr(app.tempfile, "mkdtemp", make_work)


def _clear_essay_env(monkeypatch):
    for key in ("RAG_ESSAY_MCP_DIR", "RAG_ESSAY_MCP_URL", "RAG_ESSAY_MCP_TOKEN",
                "RAG_ESSAY_PAPER_FONT", "RAG_ESSAY_TEMPLATE"):
        monkeypatch.setenv(key, "")  # recorded, so a value the app sets itself is removed at teardown
        monkeypatch.delenv(key, raising=False)


def test_start_essay_mcp_skips_unconfigured_or_external_server(app, monkeypatch):
    _clear_essay_env(monkeypatch)
    called = []
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: called.append("run"))
    monkeypatch.setattr(app.subprocess, "Popen", lambda *a, **k: called.append("Popen"))
    assert app._start_essay_mcp() is None
    assert called == []

    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", "ignored")
    monkeypatch.setenv("RAG_ESSAY_MCP_URL", "https://external.example/mcp")
    assert app._start_essay_mcp() is None
    assert called == []


def test_start_essay_mcp_skips_missing_entrypoint(app, monkeypatch, tmp_path):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path, with_index=False)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))

    assert app._start_essay_mcp() is None


@pytest.mark.parametrize("missing", ["node", "npm"])
def test_start_essay_mcp_skips_when_runtime_is_missing(
        app, monkeypatch, tmp_path, capsys, missing):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setattr(app.shutil, "which",
                        lambda name: None if name == missing else f"{name}-executable")
    monkeypatch.setattr(app.subprocess, "run",
                        lambda *a, **k: pytest.fail("runtime unavailable"))
    monkeypatch.setattr(app.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("runtime unavailable"))

    assert app._start_essay_mcp() is None
    assert "找不到 node 或 npm" in capsys.readouterr().out


def test_start_essay_mcp_installs_and_starts_with_allowlisted_environment(
        app, monkeypatch, tmp_path):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-secret")
    monkeypatch.setenv("RAG_JUDGMENT_API_KEY", "judgment-secret")
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    work = tmp_path / "work"
    _fake_tempdir(app, monkeypatch, work)
    _fake_port_socket(app, monkeypatch)
    monkeypatch.setattr(app.secrets, "token_urlsafe", lambda size: "unit-test-token")
    run_calls, popen_calls = [], []

    def fake_run(args, **kwargs):
        run_calls.append((args, kwargs))

    class Process:
        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

    def fake_popen(args, **kwargs):
        process = Process()
        popen_calls.append((args, kwargs, process))
        return process

    monkeypatch.setattr(app.subprocess, "run", fake_run)
    monkeypatch.setattr(app.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(app.atexit, "register", lambda callback: None)
    monkeypatch.setattr(app, "urlopen", lambda url, timeout: _FakeResponse())
    monkeypatch.setattr(app, "ESSAY_LOCAL", None)

    result = app._start_essay_mcp()

    assert result is not None
    origin, folder = result
    assert folder.is_dir()
    assert (work / "app" / "dist" / "src" / "index.js").is_file()
    assert len(run_calls) == 1
    npm_args, npm_kwargs = run_calls[0]
    assert npm_args == [
        "npm-executable", "ci", "--omit=dev", "--no-audit", "--no-fund", "--ignore-scripts",
    ]
    assert npm_kwargs["cwd"] == work / "app"
    assert npm_kwargs["check"] is True and npm_kwargs["timeout"] == 600
    assert npm_kwargs["stdout"] is app.subprocess.DEVNULL
    assert npm_kwargs["stderr"] is app.subprocess.DEVNULL
    args, kwargs, _ = popen_calls[0]
    assert args == ["node-executable", "dist/src/index.js"]
    assert kwargs["cwd"] == work / "app"
    child_env = kwargs["env"]
    assert child_env["HOST"] == "127.0.0.1"
    assert child_env["MCP_AUTH_TOKEN"] == "unit-test-token"
    assert child_env["ESSAY_PUBLIC_BASE_URL"] == origin
    assert "RAG_LLM_API_KEY" not in child_env
    assert "RAG_JUDGMENT_API_KEY" not in child_env
    assert app.os.environ["RAG_ESSAY_MCP_URL"] == origin + "/mcp"
    assert app.os.environ["RAG_ESSAY_MCP_TOKEN"] == child_env["MCP_AUTH_TOKEN"]
    assert "ESSAY_MCP_PAPER_FONT" not in child_env
    assert "RAG_ESSAY_TEMPLATE" not in app.os.environ


@pytest.mark.parametrize("zipped", [False, True])
def test_paper_font_accepts_only_the_pinned_file(app, monkeypatch, tmp_path, zipped):
    font = b"moe-kai-font"
    monkeypatch.setattr(app, "_PAPER_FONT_SHA256", app.hashlib.sha256(font).hexdigest())
    data = font
    if zipped:
        buffer = app.io.BytesIO()
        with app.zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "x")
            archive.writestr("other.ttf", b"another font")
            archive.writestr("字型/edukai-5.1.TTF", font)
        data = buffer.getvalue()
    monkeypatch.setenv("RAG_ESSAY_PAPER_FONT", "https://fonts.example/kai")
    monkeypatch.setattr(app, "urlopen", lambda url, timeout: _FakeResponse(data))

    assert app._paper_font(tmp_path).read_bytes() == font


def test_paper_font_rejects_other_files_and_failures(app, monkeypatch, tmp_path, capsys):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.delenv("RAG_ESSAY_PAPER_FONT", raising=False)
    assert app._paper_font(work) is None
    wrong = tmp_path / "wrong.ttf"
    wrong.write_bytes(b"not the font")
    monkeypatch.setenv("RAG_ESSAY_PAPER_FONT", str(wrong))
    assert app._paper_font(work) is None
    monkeypatch.setenv("RAG_ESSAY_PAPER_FONT", str(tmp_path / "missing-secret-name.ttf"))
    assert app._paper_font(work) is None
    output = capsys.readouterr().out
    assert "不是教育部標準楷書" in output and "FileNotFoundError" in output
    assert "missing-secret-name" not in output
    assert not list(work.iterdir())


def test_start_essay_mcp_uses_165_sheet_when_font_is_ready(app, monkeypatch, tmp_path):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path, with_node_modules=True)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    font = tmp_path / "kai.ttf"
    font.write_bytes(b"moe-kai-font")
    monkeypatch.setenv("RAG_ESSAY_PAPER_FONT", str(font))
    monkeypatch.setattr(app, "_PAPER_FONT_SHA256", app.hashlib.sha256(b"moe-kai-font").hexdigest())
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    work = tmp_path / "work"
    _fake_tempdir(app, monkeypatch, work)
    _fake_port_socket(app, monkeypatch)
    popen_calls = []

    class Process:
        def poll(self):
            return None

        def terminate(self):
            pass

    monkeypatch.setattr(app.subprocess, "Popen",
                        lambda args, **kwargs: popen_calls.append(kwargs) or Process())
    monkeypatch.setattr(app.atexit, "register", lambda callback: None)
    monkeypatch.setattr(app, "urlopen", lambda url, timeout: _FakeResponse())

    assert app._start_essay_mcp() is not None
    assert popen_calls[0]["env"]["ESSAY_MCP_PAPER_FONT"] == str(work / "edukai-5.1.ttf")
    assert app.os.environ["RAG_ESSAY_TEMPLATE"] == "police_information_essay_165"


def test_start_essay_mcp_reuses_existing_node_modules(app, monkeypatch, tmp_path):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path, with_node_modules=True)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    _fake_tempdir(app, monkeypatch, tmp_path / "work")
    _fake_port_socket(app, monkeypatch)
    run_calls, popen_calls = [], []
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: run_calls.append(a))

    class Process:
        def poll(self):
            return None

        def terminate(self):
            pass

    monkeypatch.setattr(app.subprocess, "Popen",
                        lambda args, **kwargs: popen_calls.append((args, kwargs)) or Process())
    monkeypatch.setattr(app.atexit, "register", lambda callback: None)
    monkeypatch.setattr(app, "urlopen", lambda url, timeout: _FakeResponse())

    result = app._start_essay_mcp()

    assert result is not None
    assert not run_calls
    assert popen_calls[0][1]["cwd"] == source


def test_start_essay_mcp_npm_failure_is_nonfatal_and_does_not_leak_token(
        app, monkeypatch, tmp_path, capsys):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    _fake_tempdir(app, monkeypatch, tmp_path / "work")
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(
        subprocess.CalledProcessError(1, a[0])))
    monkeypatch.setattr(app.subprocess, "Popen", lambda *a, **k: pytest.fail("unexpected Popen"))
    monkeypatch.setattr(app, "ESSAY_LOCAL", None)

    assert app._start_essay_mcp() is None
    assert "RAG_ESSAY_MCP_URL" not in app.os.environ
    assert "RAG_ESSAY_MCP_TOKEN" not in app.os.environ
    assert "CalledProcessError" in capsys.readouterr().out


def test_start_essay_mcp_health_timeout_terminates_and_hides_token(
        app, monkeypatch, tmp_path, capsys):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path, with_node_modules=True)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    _fake_tempdir(app, monkeypatch, tmp_path / "work")
    _fake_port_socket(app, monkeypatch)
    monkeypatch.setattr(app.secrets, "token_urlsafe", lambda size: "private-test-token")
    ticks = iter((0, 0, 31))
    monkeypatch.setattr(app.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(app.time, "sleep", lambda delay: None)
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    processes = []

    class Process:
        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

    def fake_popen(*args, **kwargs):
        process = Process()
        processes.append(process)
        return process

    monkeypatch.setattr(app.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(app.atexit, "register", lambda callback: None)
    monkeypatch.setattr(app, "ESSAY_LOCAL", None)

    assert app._start_essay_mcp() is None
    assert processes[0].terminated
    assert "RAG_ESSAY_MCP_URL" not in app.os.environ
    assert "RAG_ESSAY_MCP_TOKEN" not in app.os.environ
    assert "private-test-token" not in capsys.readouterr().out


def test_start_essay_mcp_early_exit_terminates(app, monkeypatch, tmp_path):
    _clear_essay_env(monkeypatch)
    source = _essay_project(tmp_path, with_node_modules=True)
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", str(source))
    monkeypatch.setattr(app.shutil, "which", lambda name: f"{name}-executable")
    _fake_tempdir(app, monkeypatch, tmp_path / "work")
    _fake_port_socket(app, monkeypatch)

    class Process:
        terminated = False

        def poll(self):
            return 1

        def terminate(self):
            self.terminated = True

    process = Process()
    monkeypatch.setattr(app.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(app.atexit, "register", lambda callback: None)
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: pytest.fail("health after process exit"))
    monkeypatch.setattr(app, "ESSAY_LOCAL", None)

    assert app._start_essay_mcp() is None
    assert process.terminated
    assert "RAG_ESSAY_MCP_URL" not in app.os.environ
    assert "RAG_ESSAY_MCP_TOKEN" not in app.os.environ


def test_public_essay_url_returns_external_url_without_local_mcp(app, monkeypatch):
    monkeypatch.setattr(app, "ESSAY_LOCAL", None)
    url = "https://external.example/download.pdf"
    assert app._public_essay_url(url, "pdf") == url


def test_public_essay_url_copies_valid_file_and_uses_space_host(app, monkeypatch, tmp_path):
    handle = "a1" * 18
    origin = "http://127.0.0.1:43210"
    folder = tmp_path / "downloads"
    monkeypatch.setattr(app, "ESSAY_LOCAL", (origin, folder))
    monkeypatch.setenv("SPACE_HOST", "police-exam.hf.space")
    url = f"{origin}/downloads/{handle}/answer.pdf"
    monkeypatch.setattr(app, "urlopen", lambda actual, timeout: (
        _FakeResponse(b"%PDF-data") if actual == url and timeout == 30 else pytest.fail("bad fetch")))

    public = app._public_essay_url(url, "pdf")

    target = folder / handle / "申論擬答.pdf"
    assert target.read_bytes() == b"%PDF-data"
    assert public == f"https://police-exam.hf.space/gradio_api/file={target.as_posix()}"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:43211/downloads/" + "a1" * 18 + "/answer.pdf",
    "http://127.0.0.1:43210/downloads/" + "g1" * 18 + "/answer.pdf",
    "http://127.0.0.1:43210/downloads/" + "a1" * 18 + "/../answer.pdf",
    "http://127.0.0.1:43210/downloads/" + "a1" * 18 + "/answer..pdf",
    "http://127.0.0.1:43210/downloads/" + "a1" * 18 + "/folder/answer.pdf",
])
def test_public_essay_url_rejects_invalid_local_urls(app, monkeypatch, tmp_path, url):
    folder = tmp_path / "downloads"
    monkeypatch.setattr(app, "ESSAY_LOCAL", ("http://127.0.0.1:43210", folder))
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: pytest.fail("invalid URL fetched"))

    assert app._public_essay_url(url, "pdf") == ""
    assert not folder.exists()


def test_public_essay_url_rejects_oversize_and_fetch_errors(app, monkeypatch, tmp_path):
    handle = "b2" * 18
    origin = "http://127.0.0.1:43210"
    folder = tmp_path / "downloads"
    monkeypatch.setattr(app, "ESSAY_LOCAL", (origin, folder))
    url = f"{origin}/downloads/{handle}/answer.pdf"
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: _FakeResponse(b"x" * 20_000_001))
    assert app._public_essay_url(url, "pdf") == ""
    assert not folder.exists()
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    assert app._public_essay_url(url, "pdf") == ""
    assert not folder.exists()


def test_public_essay_url_uses_local_fallback_port(app, monkeypatch, tmp_path):
    handle = "c3" * 18
    origin = "http://127.0.0.1:43210"
    folder = tmp_path / "downloads"
    monkeypatch.setattr(app, "ESSAY_LOCAL", (origin, folder))
    monkeypatch.delenv("SPACE_HOST", raising=False)
    monkeypatch.setenv("RAG_PORT", "8123")
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: _FakeResponse(b"docx"))
    public = app._public_essay_url(f"{origin}/downloads/{handle}/answer.docx", "docx")

    assert public.startswith("http://127.0.0.1:8123/gradio_api/file=")


def test_essay_reply_uses_public_encoded_download_link(app, monkeypatch, tmp_path):
    handle = "d4" * 18
    origin = "http://127.0.0.1:43210"
    folder = tmp_path / "downloads"
    monkeypatch.setattr(app, "ESSAY_LOCAL", (origin, folder))
    monkeypatch.setenv("SPACE_HOST", "police-exam.hf.space")
    monkeypatch.setattr(app, "urlopen", lambda *a, **k: _FakeResponse(b"pdf"))
    reply = app._essay_reply({
        "title": "警察題目", "sections": [],
        "layout": {"totalLines": 10, "pagesUsed": 1, "remainingLines": 5},
        "files": [{"format": "pdf", "url": f"{origin}/downloads/{handle}/answer.pdf"}],
    })

    assert "[下載 PDF](https://police-exam.hf.space/gradio_api/file=" in reply
    assert "%E7%94%B3%E8%AB%96%E6%93%AC%E7%AD%94.pdf)" in reply
    assert origin not in reply


def test_package_space_includes_only_required_essay_mcp_files(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "essay-mcp"
    for relative in (
        "dist/src/index.js", "dist/src/other.js", "dist/tests/test.js",
        "templates/essay.md", "assets/logo.svg", "package.json", "package-lock.json",
        "node_modules/ignored.js", ".git/config",
    ):
        file = source / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("fixture", encoding="utf-8")
    output = tmp_path / "space-with-essay"
    command = [sys.executable, str(root / "scripts/rag/package_space.py"),
               "--out", str(output), "--essay-mcp", str(source)]

    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert all((output / relative).is_file() for relative in (
        "essay-mcp/dist/src/index.js", "essay-mcp/dist/src/other.js",
        "essay-mcp/templates/essay.md", "essay-mcp/assets/logo.svg",
        "essay-mcp/package.json", "essay-mcp/package-lock.json",
    ))
    assert (output / "packages.txt").read_bytes() == b"fonts-noto-cjk\n"
    assert not (output / "essay-mcp/dist/tests").exists()
    assert not (output / "essay-mcp/node_modules").exists()
    assert not (output / "essay-mcp/.git").exists()


@pytest.mark.parametrize("built, missing", [(False, "前端 build"), (True, "--essay-mcp")])
def test_package_space_strict_refuses_an_incomplete_deployment(tmp_path, monkeypatch, capsys, built, missing):
    from scripts.rag import package_space
    root = tmp_path / "root"
    (root / "space/web/dist").mkdir(parents=True)
    if built:
        (root / "space/web/dist/index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr(package_space, "ROOT", root)
    monkeypatch.setattr(sys, "argv", ["package_space.py", "--strict", "--out", str(tmp_path / "space")])
    with pytest.raises(SystemExit):
        package_space.main()
    assert missing in capsys.readouterr().err and not (tmp_path / "space").exists()


def test_package_space_rejects_missing_essay_entry_before_output_creation(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "bad-essay-mcp"
    source.mkdir()
    output = tmp_path / "must-not-exist"
    command = [sys.executable, str(root / "scripts/rag/package_space.py"),
               "--out", str(output), "--essay-mcp", str(source)]

    # PYTHONUTF8: on Windows the child would otherwise print its Chinese error in the console code page
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                               env={**os.environ, "PYTHONUTF8": "1"})

    assert completed.returncode != 0
    assert "dist/src/index.js" in completed.stderr + completed.stdout
    assert not output.exists()

def test_conflicted_answer_is_not_presented_as_final_in_space(app):
    item = {"rank": 1, "question_id": "x", "type": "choice", "stem": "題目",
            "answer": "C", "answer_status": "normal",
            "options": {"A": "第一選項", "C": "第三選項"},
            "answer_conflicts": [{"value": "C"}, {"value": "D"}],
            "citations": [{"path": "a", "category": "甲", "year": 106,
                           "subject": "科目", "number": 47,
                           "question_pdf_url": "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=Q&code=106130"}]}
    rendered = app.render([item])
    assert "答案：待核實" in rendered and "原始答案存在歧異" in rendered
    assert "答案：C" not in rendered and "--json" not in rendered
    assert "題幹：題目" in rendered and "(C) 第三選項" in rendered
    assert "[開啟考選部原始試題]" in rendered


def test_conflict_space_links_to_official_answer_and_explains_corrections(app):
    official = "https://wwwq.moex.gov.tw/exam/wHandExamQandA_File.ashx?t=S&code=106130"
    citation = {"path": "a", "category": "甲", "year": 106, "subject": "英文", "number": 47,
                "question_pdf_url": None, "answer_pdf_url": official}
    item = {"rank": 1, "question_id": "x", "stem": "題目", "answer_conflicts": [{"value": "B"}],
            "citations": [citation]}
    rendered = app.render([item])
    assert f"[開啟考選部原始答案（須另查更正）]({official})" in rendered
    assert "[考選部考畢試題與更正答案查詢](https://wwwq.moex.gov.tw/exam/wFrmExamQandASearch.aspx)" in rendered
    citation["answer_pdf_url"] = "https://attacker.example/fake"
    rendered = app.render([item])
    assert "attacker.example" not in rendered and "非考選部原始答案" in rendered
    citation["answer_pdf_url"] = official.replace("t=S", "t=Q")
    assert "[開啟考選部原始答案" not in app.render([item])
    citation["question_pdf_url"] = official
    assert "[開啟考選部原始試題" not in app.render([item])
    citation["answer_pdf_url"] = official + ")[假連結](https://attacker.example/"
    rendered = app.render([item])
    assert "](https://attacker.example/" not in rendered
    for separator in ("\r", "\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
        citation["answer_pdf_url"] = official + separator + "答案：D"
        assert "答案：D" not in app.render([item])
        citation["question_pdf_url"] = official + separator + "答案：D"
        assert "答案：D" not in app.render([item])
    item["citations"] = [{**citation, "path": str(i), "number": i, "question_pdf_url": None,
                          "answer_pdf_url": official if i == 3 else None} for i in range(4)]
    rendered = app.render([item])
    assert "第3題" in rendered and f"[開啟考選部原始答案（須另查更正）]({official})" in rendered
    item["options"] = {"A": "選項\u2028答案：D"}
    assert "答案：D" not in app.render([item]).splitlines()


def test_legacy_vector_search_displays_migration_warning(app):
    app.retriever = SimpleNamespace(meta={"schema_version": 2}, search=lambda *a, **k: [])
    app.mode, app.options = "hybrid", {}
    assert "舊版" in app.run_search("警察") and "尚未遷移" in app.run_search("警察")
    app.mode = "keyword"
    assert "尚未遷移" not in app.run_search("警察")
    app.mode = "vector"
    app.retriever.meta["embedding_text_version"] = 2
    assert "尚未遷移" not in app.run_search("警察")


def _chat_evidence(stem="查證身分題", *, low_confidence=False):
    question = {
        "rank": 1, "question_id": "q1", "type": "choice", "stem": stem,
        "options": {"A": "依法查證"}, "answer": "A", "answer_status": "normal",
        "answer_source": "moex_official",
        "citations": [{"path": "a", "category": "行政警察", "year": 115,
                       "subject": "警察法規", "number": 1}],
    }
    if low_confidence:
        question["low_confidence"] = True
    law = {
        "law_name": "警察職權行使法", "article_no": "第6條",
        "law_modified_date": "20251006", "content": "警察得依法查證身分。",
        "url": "https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode=D0080145",
    }
    return [question], [law]


def _set_chat_search(app, monkeypatch, results=None, laws=None):
    questions, statutes = _chat_evidence()
    results = questions if results is None else results
    laws = statutes if laws is None else laws
    searched = []

    def search(query, law_count=None):
        searched.append((query, threading.get_ident()))
        return results, laws, 12.0, ""

    monkeypatch.setattr(app, "_search_data", search)
    app._answer_cache.clear()
    app._answer_requests.clear()
    return searched


def _run_chat(app, message, history=None):
    updates = list(app.chat(message, history or []))
    return updates, updates[-1][0]


@pytest.mark.parametrize(("message", "expected"), [
    ("批改：題目\n答案：作答", ("題目", "作答")),
    ("批改:題目 我的作答:作答", ("題目", "作答")),
    ("幫我改這題申論：題目 我的答案：作答", ("題目", "作答")),
    ("批改：請就警察職權行使法分項作答：一、查證身分的要件為何？\n答案：依法令判斷",
     ("請就警察職權行使法分項作答：一、查證身分的要件為何？", "依法令判斷")),
    ("批改：題目提及答案：為何\n作答：內容", ("題目提及答案：為何", "內容")),
    # a line-start marker wins over 「我的答案：」 quoted inside the question
    ("批改：題目本身有我的答案：字樣\n答案：作答", ("題目本身有我的答案：字樣", "作答")),
    ("申論：請說明警察職權", None),
    ("警察可以查證身分嗎？", None),
    ("批改申論題有哪些技巧？", None),
])
def test_parse_grade_request_explicit_formats_only(app, message, expected):
    assert app._parse_grade_request(message) == expected


@pytest.mark.parametrize("message", [
    "批改：題目", "批改：\n答案：作答", "批改：題目\n答案：",
    "批改：請就警察職權行使法分項作答：一、查證身分的要件為何",
])
def test_grade_request_missing_question_or_answer_shows_format(app, monkeypatch, message):
    searched = []
    monkeypatch.setattr(app, "_search_data", lambda *args, **kwargs: searched.append(args))
    _, messages = _run_chat(app, message)
    assert "格式範例：批改：題目文字" in messages[-1]["content"]
    assert not searched


def test_grade_request_allows_4000_chars_but_limits_each_field_to_2000(app, monkeypatch):
    assert app._parse_grade_request("批改：" + "題" * 1000 + "\n答案：" + "答" * 1000) is not None
    assert app._parse_grade_request("批改：" + "題" * 2001 + "\n答案：作答")[0] is not None
    searched = []
    monkeypatch.setattr(app, "_search_data", lambda *args, **kwargs: searched.append(args))
    _, messages = _run_chat(app, "批改：" + "題" * 2001 + "\n答案：作答")
    assert "題目與作答各自請勿超過 2,000 字。" in messages[-1]["content"]
    assert not searched


def test_grade_request_rejects_messages_over_4000_chars(app):
    _, messages = _run_chat(app, "批改：" + "題" * 2000 + "\n答案：" + "答" * 2000)
    assert "批改訊息請勿超過 4,000 字。" in messages[-1]["content"]


def test_grade_request_searches_only_question_and_includes_sources(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    searched = _set_chat_search(app, monkeypatch)
    generated = []
    monkeypatch.setattr(app, "grade_essay", lambda q, a, results, laws: generated.append((q, a)) or {
        "status": "ok", "grounded": "## 批改總分：80 / 100"})
    _, messages = _run_chat(app, "批改：題目文字\n答案：作答文字")
    assert searched[0][0] == "題目文字"
    assert generated == [("題目文字", "作答文字")]
    assert "## 批改總分：80 / 100" in messages[-2]["content"]
    assert "[題1]" in messages[-1]["content"] and "[條1]" in messages[-1]["content"]


def test_grade_request_without_ai_shows_configuration_message(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    monkeypatch.delenv("RAG_LLM_FALLBACK_API_KEY", raising=False)
    _set_chat_search(app, monkeypatch)
    _, messages = _run_chat(app, "批改：題目\n答案：作答")
    assert "尚未設定 AI 服務" in messages[-2]["content"]


def test_grade_request_reply_is_sanitized_but_keeps_score_table(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "grade_essay", lambda *args, **kwargs: {
        "status": "ok",
        "grounded": ("## 批改總分：80 / 100\n\n| 項目 | 得分 | 說明 |\n|---|---:|---|\n"
                     "| 爭點是否完整 | 20 / 25 | 只看 ![pixel](https://example.com/pixel) "
                     "[參考](https://evil.example) <script>x</script> |\n\n"
                     "### 改寫建議\n- 補上要件")})
    _, messages = _run_chat(app, "批改：題目\n答案：作答")
    rendered = messages[-2]["content"]
    assert "example.com/pixel" not in rendered and "evil.example" not in rendered
    assert "<script>" not in rendered and "&lt;script&gt;" in rendered
    assert "批改總分：80 / 100" in rendered and "| 項目 |" in rendered
    assert "| 爭點是否完整 | 20 / 25 |" in rendered and "### 改寫建議" in rendered


@pytest.mark.parametrize(("query", "law_names", "expected"), [
    ("試比較行政罰與刑罰之異同", (),
     ["試比較行政罰與刑罰之異同", "行政罰", "刑罰之異同"]),
    ("試比較行政罰與刑罰之異同", ("中華民國刑法",),
     ["試比較行政罰與刑罰之異同", "行政罰", "中華民國刑法 刑罰之異同"]),
    ("試比較集會遊行法與社會秩序維護法對聚眾活動之規範",
     ("集會遊行法", "社會秩序維護法"),
     ["試比較集會遊行法與社會秩序維護法對聚眾活動之規範",
      "集會遊行法", "社會秩序維護法對聚眾活動之規範"]),
    ("試比較家庭暴力防治法之保護令與刑事訴訟法之羈押",
     ("家庭暴力防治法", "刑事訴訟法"),
     ["試比較家庭暴力防治法之保護令與刑事訴訟法之羈押",
      "家庭暴力防治法之保護令", "刑事訴訟法之羈押"]),
    ("行政執行法之即時強制與警察職權行使法之管束",
     ("行政執行法", "警察職權行使法"),
     ["行政執行法之即時強制與警察職權行使法之管束",
      "行政執行法之即時強制", "警察職權行使法之管束"]),
    ("比較警察職權行使法第6條之要件與第7條之要件", ("警察職權行使法",),
     ["比較警察職權行使法第6條之要件與第7條之要件",
      "警察職權行使法第6條之要件", "警察職權行使法第7條之要件"]),
    ("試說明行政處分之撤銷與廢止之異同", (),
     ["試說明行政處分之撤銷與廢止之異同", "行政處分之撤銷", "行政處分之廢止之異同"]),
    ("請說明警察職權行使法、行政執行法與刑法之關係",
     ("警察職權行使法", "行政執行法", "中華民國刑法"),
     ["請說明警察職權行使法、行政執行法與刑法之關係",
      "警察職權行使法", "行政執行法", "中華民國刑法之關係"]),
    ("就警察實務而言，比例原則與信賴保護原則之差異", (),
     ["就警察實務而言，比例原則與信賴保護原則之差異",
      "比例原則", "信賴保護原則之差異"]),
    ("試述通訊保障及監察法與刑法之異同",
     ("通訊保障及監察法", "中華民國刑法"),
     ["試述通訊保障及監察法與刑法之異同",
      "通訊保障及監察法", "中華民國刑法之異同"]),
    ("比較甲說與乙說之差異", (), ["比較甲說與乙說之差異"]),
    ("做法與看法之差異", (), ["做法與看法之差異"]),
    ("試述警察實施臨檢之方法與相關法規", (),
     ["試述警察實施臨檢之方法與相關法規"]),
    ("比較警察法與辦法之關係", ("警察法",), ["比較警察法與辦法之關係"]),
    ("警察職權行使法中查證身分之要件與程序", ("警察職權行使法",),
     ["警察職權行使法中查證身分之要件與程序"]),
    ("請依 ISO/IEC 27037 說明數位證據處理的四個階段及其要求", (),
     ["請依 ISO/IEC 27037 說明數位證據處理的四個階段及其要求"]),
])
def test_essay_law_queries_split_only_clear_pairs(app, query, law_names, expected):
    assert app._essay_law_queries(query, law_names=law_names) == expected


def test_essay_law_merge_deduplicates_and_caps_each_law(app):
    def article(law_name, article_no):
        return {"law_name": law_name, "article_no": article_no}

    rankings = [
        [article("甲法", f"第{i}條") for i in range(1, 6)],
        [article("甲法", "第1條"), article("乙法", "第1條"),
         article("甲法", "第6條"), article("乙法", "第2條")],
        [article("乙法", "第1條"), article("乙法", "第2條"),
         article("乙法", "第3條"), article("乙法", "第4條")],
    ]

    merged = app._merge_essay_laws(rankings, 8)
    identities = [(item["law_name"], item["article_no"]) for item in merged]

    assert len(merged) == len(set(identities)) == 8
    assert {name: sum(item["law_name"] == name for item in merged)
            for name in ("甲法", "乙法")} == {"甲法": 6, "乙法": 2}


def _reference_law_app(app, monkeypatch, notes, slots="3"):
    monkeypatch.setenv("RAG_ESSAY_REF_LAWS", slots)
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("刑事訴訟法", "刑法", "家庭暴力防治法"))
    monkeypatch.setattr(app, "_essay_law_aliases", lambda: {"刑訴法": "刑事訴訟法"})
    monkeypatch.setattr(app, "law_min_score", None)
    calls = []

    class FakeRetriever:
        def search_laws(self, query, k, **kwargs):
            return [{"law_name": "家庭暴力防治法", "article_no": f"第{i}條", "content": "", "rank": i}
                    for i in range(1, k + 1)]

        def search_refs(self, query, k, **kwargs):
            calls.append(k)
            return notes

        def get_laws(self, identities):
            return [{"law_name": law, "article_no": article, "content": "", "rank": 1, "score": 0}
                    for law, article in identities if article != "第999條"]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    return calls


def _law_ids(laws):
    return [law["law_name"][:2] + law["article_no"] for law in laws]


def test_essay_laws_take_the_articles_similar_answers_cite(app, monkeypatch):
    notes = [
        {"kind": "slide", "laws": ["刑法第1條"]},  # only model answers vote
        {"kind": "essay_answer", "laws": ["刑訴法第131條之1", "刑事訴訟法第999條", "刑法施行法第3條", "比例原則",
                                          "家庭暴力防治法第7條", None]},
        {"kind": "essay_answer", "laws": ["刑事訴訟法第158條之4", "刑事訴訟法第131條之1"]},
        {"kind": "essay_answer", "laws": None},
    ]
    calls = _reference_law_app(app, monkeypatch, notes)
    laws = app._search_essay_laws("員警未經同意搜索是否合法？", 8, {})
    # the first five stay; of the last three, 第8條 leaves: 第7條 is cited by a note and 第6條 ranked higher.
    # 第158條之4 has one weak tag, 第999條 is not indexed, and the total is still eight
    assert _law_ids(laws) == [*(f"家庭第{i}條" for i in range(1, 8)), "刑事第131-1條"]
    assert [law["rank"] for law in laws] == list(range(1, 9)) and calls == [24]


def test_essay_laws_named_in_the_question_are_never_replaced(app, monkeypatch):
    notes = [{"kind": "essay_answer", "laws": [f"刑事訴訟法第{i}條" for i in range(1, 6)]}]
    _reference_law_app(app, monkeypatch, notes)
    laws = _law_ids(app._search_essay_laws("試述家庭暴力防治法第8條之要件", 8, {}))
    assert "家庭第8條" in laws and len(laws) == 8 and sum(law.startswith("刑事") for law in laws) == 2


def test_essay_laws_keep_a_law_the_question_names_and_need_more_than_a_weak_tag(app, monkeypatch):
    notes = [{"kind": "essay_answer", "laws": [f"刑事訴訟法第{i}條" for i in range(1, 6)]},
             {"kind": "essay_answer", "laws": ["刑事訴訟法第9條"]}]
    _reference_law_app(app, monkeypatch, notes, "4")
    found = ([{"law_name": "家庭暴力防治法", "article_no": f"第{i}條", "content": ""} for i in range(1, 7)]
             + [{"law_name": "刑法", "article_no": f"第{i}條", "content": ""} for i in (1, 2)])
    laws = _law_ids(app._swap_in_reference_laws(
        "試述家庭暴力防治法與刑法之關係", found, 4, {}, app._essay_law_names(), {}, set()))
    # both 刑法 articles were last in line; without them half the question would have nothing to cite
    assert laws[:6] == [*(f"家庭第{i}條" for i in range(1, 5)), "刑法第1條", "刑法第2條"]
    assert laws[6:] == ["刑事第1條", "刑事第2條"]
    # the second note alone (weight 1/3) may not bring an article in
    notes[0]["laws"] = []
    assert "刑事第9條" not in _law_ids(app._search_essay_laws("搜索是否合法？", 8, {}))


@pytest.mark.parametrize("slots", ["0", "abc", "-1"])
def test_essay_laws_ignore_notes_when_switched_off(app, monkeypatch, slots):
    calls = _reference_law_app(app, monkeypatch, [{"kind": "essay_answer", "laws": ["刑法第1條"]}], slots)
    assert _law_ids(app._search_essay_laws("搜索是否合法？", 8, {})) == [f"家庭第{i}條" for i in range(1, 9)]
    assert not calls


def test_essay_laws_use_similar_answers_by_default(app, monkeypatch):
    monkeypatch.delenv("RAG_ESSAY_REF_LAWS", raising=False)
    assert app._essay_ref_law_slots() == 3


def _planned_app(app, monkeypatch, plan, found=8):
    """Search finds 家暴法 1..n; the model asks for `plan`; 第999條 is not indexed."""
    _reference_law_app(app, monkeypatch, [], "0")
    monkeypatch.setattr(app, "plan_enabled", lambda: True)
    monkeypatch.setattr(app, "law_k", 3)
    asked = []
    monkeypatch.setattr(app, "plan_articles", lambda query, names: asked.append(query) or plan)
    monkeypatch.setattr(app, "_search_data", lambda query, laws=None, **kwargs: (
        [], [{"law_name": "家庭暴力防治法", "article_no": f"第{i}條", "content": "", "rank": i}
             for i in range(1, (found if laws else 3) + 1)], 0, ""))
    app._article_plans.clear()
    app._answer_requests.clear()
    return asked


def test_plan_brings_in_the_articles_the_model_names(app, monkeypatch):
    asked = _planned_app(app, monkeypatch, [("刑訴法", "第131條之1"), ("家庭暴力防治法", "第2條"),
                                            ("刑事訴訟法", "第999條"), ("外星法", "第1條")])
    laws = app._search_turn("警察可以進屋搜索嗎？")[1]
    assert _law_ids(laws) == ["刑事第131-1條", "家庭第2條", "家庭第1條", "家庭第3條"]
    assert [law["rank"] for law in laws] == [1, 2, 3, 4]
    assert [law.get("planned") for law in laws] == [True, None, None, None]
    # a later turn that points at [條1] repeats the search and must number the articles the same way
    assert app._search_turn("警察可以進屋搜索嗎？")[1] == laws and len(asked) == 1


def test_plan_replaces_essay_articles_and_never_adds_any(app, monkeypatch):
    _planned_app(app, monkeypatch, [("刑事訴訟法", f"第{i}條") for i in range(1, 9)], found=9)
    laws = _law_ids(app._search_turn("試述家庭暴力防治法第8條與搜索之關係", laws=8)[1])
    # the article the question cites stays, the plan takes five places and search its best two; the ninth is the
    # article a top hit refers to, which was never one of the eight
    assert laws == ["家庭第8條", *(f"刑事第{i}條" for i in range(1, 6)), "家庭第1條", "家庭第2條", "家庭第9條"]


def test_plan_keeps_the_places_similar_answers_filled(app, monkeypatch):
    _planned_app(app, monkeypatch, [("刑事訴訟法", f"第{i}條") for i in range(1, 9)])
    monkeypatch.setenv("RAG_ESSAY_REF_LAWS", "3")
    laws = _law_ids(app._search_turn("試述搜索", laws=8)[1])
    assert laws == [*(f"刑事第{i}條" for i in range(1, 6)), "家庭第6條", "家庭第7條", "家庭第8條"]


@pytest.mark.parametrize("question", ["家庭暴力防治法第7條規定什麼？", "列出家庭暴力防治法的考題", "112年行政警察10題"])
def test_plan_is_skipped_when_the_question_gives_the_article_or_lists_papers(app, monkeypatch, question):
    asked = _planned_app(app, monkeypatch, [("刑事訴訟法", "第1條")])
    assert len(app._search_turn(question)[1]) == 3 and not asked


def test_plan_follows_what_this_turn_asks_not_an_article_named_earlier(app, monkeypatch):
    asked = _planned_app(app, monkeypatch, [("刑事訴訟法", "第1條")])
    app._search_turn("那如果我拒絕呢？", "家庭暴力防治法第7條規定什麼？")
    assert asked == ["家庭暴力防治法第7條規定什麼？ 那如果我拒絕呢？"]


def test_plan_naming_nothing_indexed_changes_nothing(app, monkeypatch):
    _planned_app(app, monkeypatch, [("刑事訴訟法", "第999條")])
    monkeypatch.setenv("RAG_ESSAY_REF_LAWS", "3")
    assert _law_ids(app._search_turn("試述搜索", laws=8)[1]) == [f"家庭第{i}條" for i in range(1, 9)]


def test_a_cached_answer_is_not_shown_with_other_articles(app, monkeypatch):
    app._answer_cache.clear()
    monkeypatch.setattr(app, "chat_enabled", lambda: True)
    made = []

    def generate(query, results, laws, history=()):
        made.append(_law_ids(laws))
        return {"status": "ok", "grounded": f"見{_law_ids(laws)[0]}[條1]"}

    plain, planned = ([{"law_name": law, "article_no": "第1條"}] for law in ("家庭暴力防治法", "刑事訴訟法"))
    for laws in (plain, plain, planned, planned):
        assert app._cached_chat_answer("問題", [], laws, generate=generate)["grounded"].startswith(f"見{_law_ids(laws)[0]}")
    assert made == [["家庭第1條"], ["刑事第1條"]]
    app._answer_cache.clear()


def test_plan_failure_leaves_the_search_results(app, monkeypatch):
    asked = _planned_app(app, monkeypatch, None)
    assert _law_ids(app._search_turn("什麼是搜索？")[1]) == ["家庭第1條", "家庭第2條", "家庭第3條"]
    app._search_turn("什麼是搜索？")
    assert len(asked) == 1  # a failing service is not asked again for every turn
    app._article_plans["什麼是搜索？"] = (app.time.monotonic() - 1, ())
    app._search_turn("什麼是搜索？")
    assert len(asked) == 2


def test_plan_makes_no_call_once_the_hourly_cap_is_reached(app, monkeypatch):
    asked = _planned_app(app, monkeypatch, [("刑事訴訟法", "第1條")])
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    app._answer_requests.append((app.time.monotonic(), object()))
    assert len(app._search_turn("什麼是搜索？")[1]) == 3 and not asked and not app._article_plans
    app._answer_requests.clear()
    app._search_turn("什麼是搜索？")
    assert len(asked) == 1


def test_essay_law_merge_backfills_unused_quota_from_original(app):
    original = [{"law_name": "甲法", "article_no": f"第{i}條"} for i in range(1, 9)]
    other = [{"law_name": "乙法", "article_no": "第1條"}]

    assert app._merge_essay_laws([original, []], 8) == original
    merged = app._merge_essay_laws([original, other], 8, {"乙法"})

    assert len(merged) == 8
    assert [(item["law_name"], item["article_no"]) for item in merged[:6]] == [
        ("甲法", f"第{i}條") for i in range(1, 7)]
    assert sum(item["law_name"] == "乙法" for item in merged) == 1


def test_essay_law_merge_reserves_each_new_law_and_preserves_original_prefix(app):
    for a_count in (3, 5):
        original = ([{"law_name": "甲法", "article_no": f"A{i}"}
                     for i in range(1, a_count + 1)]
                    + [{"law_name": "丁法", "article_no": f"D{i}"}
                       for i in range(1, 9 - a_count)])
        sub_a = [{"law_name": "丁法", "article_no": f"D{i}"} for i in range(9, 13)]
        sub_b = ([{"law_name": "丁法", "article_no": f"D{i}"} for i in range(13, 16)]
                 + [{"law_name": "乙法", "article_no": f"B{i}"} for i in range(1, 5)])
        merged = app._merge_essay_laws([original, sub_a, sub_b], 8)
        identities = [(item["law_name"], item["article_no"]) for item in merged]
        available = {(item["law_name"], item["article_no"])
                     for ranking in (original, sub_a, sub_b) for item in ranking}
        original_prefix = [(item["law_name"], item["article_no"]) for item in original[:6]]
        positions = [identities.index(item) for item in original_prefix]

        assert positions == sorted(positions)
        assert sum(item["law_name"] == "乙法" for item in merged) >= 2
        assert len(merged) == len(set(identities)) == min(8, len(available))

    short = [{"law_name": "甲法", "article_no": "A1"},
             {"law_name": "甲法", "article_no": "A2"}]
    assert len(app._merge_essay_laws(
        [short, [{"law_name": "乙法", "article_no": "B1"}]], 8, {"乙法"})) == 3

    scarce = app._merge_essay_laws([
        [{"law_name": "甲法", "article_no": "A1"}],
        [{"law_name": "乙法", "article_no": f"B{i}"} for i in range(1, 3)],
        [{"law_name": "丙法", "article_no": f"C{i}"} for i in range(1, 3)],
    ], 3)
    assert [(item["law_name"], item["article_no"]) for item in scarce] == [
        ("乙法", "B1"), ("乙法", "B2"), ("丙法", "C1")]


def test_essay_law_merge_reserves_target_already_in_original(app):
    original = ([{"law_name": "甲法", "article_no": f"A{i}"} for i in range(1, 7)]
                + [{"law_name": "乙法", "article_no": "B1"},
                   {"law_name": "甲法", "article_no": "A7"}])
    subquery = [{"law_name": "乙法", "article_no": f"B{i}"} for i in range(2, 5)]

    merged = app._merge_essay_laws([original, subquery], 8, {"乙法"})

    assert [(item["law_name"], item["article_no"]) for item in merged] == [
        ("甲法", f"A{i}") for i in range(1, 7)
    ] + [("乙法", "B1"), ("乙法", "B2")]


@pytest.mark.parametrize("compound", ["涉及", "參與", "給與", "和解", "與其", "以及", "及時", "及於"])
def test_essay_pair_connector_ignores_common_compound_words(app, compound):
    assert app._ESSAY_PAIR_CONNECTOR.search(compound) is None


def test_essay_query_keeps_topic_after_involving_word(app):
    query = "試論警察臨檢涉及行政處分與比例原則"

    assert app._essay_law_queries(query, law_names=()) == [
        query, "警察臨檢涉及行政處分", "比例原則"]


def test_essay_query_does_not_copy_law_prefix_over_right_subject(app):
    query = "試比較刑事訴訟法之羈押與行政罰之裁罰"

    assert app._essay_law_queries(query, law_names=("刑事訴訟法", "行政罰法")) == [
        query, "刑事訴訟法之羈押", "行政罰之裁罰"]


def test_essay_query_inherits_abbreviation_and_selects_penal_code_deterministically(app):
    assert app._essay_law_queries("比較刑法第32條與第33條") == [
        "比較刑法第32條與第33條", "中華民國刑法第32條", "中華民國刑法第33條"]
    assert app._essay_law_queries("比較警職法第6條與第7條") == [
        "比較警職法第6條與第7條", "警察職權行使法第6條", "警察職權行使法第7條"]
    result = app._essay_law_queries(
        "試比較行政罰與刑罰之異同", law_names=("備用刑法", "中華民國刑法"))
    assert "中華民國刑法 刑罰之異同" in result


def test_single_essay_subquery_preserves_original_search(app):
    query = "查證身分之程序"
    result = [{"law_name": "警察職權行使法", "article_no": "第6條"}]
    calls = []
    app.retriever = type("Retriever", (), {
        "search_laws": lambda self, text, **kwargs: calls.append((text, kwargs)) or result,
    })()
    app.law_min_score = 0.47

    actual = app._search_essay_laws(query, 8, {})

    assert actual is result
    assert len(calls) == 1 and calls[0][0] == query
    assert calls[0][1]["min_vector_score"] == 0.47


def test_essay_laws_follow_articles_a_hit_applies(app, monkeypatch):
    hit = {"law_name": "刑事訴訟法", "article_no": "第43-1條",
           "content": "第四十一條、第四十二條之規定，於司法警察行搜索時，準用之。"}
    pointed = {"刑事訴訟法第41條": {"law_name": "刑事訴訟法", "article_no": "第41條", "content": "訊問…筆錄"},
               "刑事訴訟法第42條": {"law_name": "刑事訴訟法", "article_no": "第42條", "content": "搜索…筆錄"}}
    app.retriever = type("Retriever", (), {
        "search_laws": lambda self, text, **kwargs: [pointed[text]] if text in pointed else [hit],
    })()
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("刑事訴訟法",))

    actual = app._search_essay_laws("搜索紀錄方式", 8, {})

    assert [law["article_no"] for law in actual] == ["第43-1條", "第41條", "第42條"]
    assert [law["rank"] for law in actual[1:]] == [2, 3]


@pytest.mark.parametrize(("content", "expected"), [
    # 民事訴訟法 is not indexed: its articles are skipped, never fetched from the source law
    ("民事訴訟法第四十八條、第四十九條之規定，於本節準用之。", ["第36條"]),
    ("本法第四十八條之規定，於本節準用之。", ["第36條", "第48條"]),
    ("依中華民國刑法規定處罰者，第四十八條之規定不適用之。", ["第36條"]),
    # 刑事訴訟法第243條: paragraph 1 names 刑法, paragraph 2 applies the source law's own articles
    ("刑法第一百十六條請求乃論之罪，得令知該管檢察官。\n第四十八條及第四十九條之規定，於外國政府之請求準用之。",
     ["第36條", "第48條", "第49條"]),
])
def test_essay_laws_never_give_another_laws_articles_to_the_source_law(app, monkeypatch, content, expected):
    hit = {"law_name": "行政訴訟法", "article_no": "第36條", "content": content}
    pointed = {f"行政訴訟法第{n}條": {"law_name": "行政訴訟法", "article_no": f"第{n}條", "content": "…"}
               for n in (48, 49)}
    app.retriever = type("Retriever", (), {
        "search_laws": lambda self, text, **kwargs: [pointed[text]] if text in pointed else [hit],
    })()
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("行政訴訟法", "中華民國刑法"))

    assert [law["article_no"] for law in app._search_essay_laws("準用", 8, {})] == expected


def test_general_search_keeps_single_law_query(app):
    query = "試比較行政罰與刑罰之異同"
    law_calls = []
    app.retriever = type("Retriever", (), {
        "meta": None,
        "search": lambda self, *args, **kwargs: [],
        "search_laws": lambda self, text, **kwargs: law_calls.append((text, kwargs)) or [],
    })()
    app.mode, app.options, app.law_k, app.law_min_score = "hybrid", {}, 3, 0.4

    app._search_data(query)

    assert [text for text, _ in law_calls] == [query]
    assert law_calls[0][1]["min_vector_score"] == 0.4


def test_article_followup_carries_the_law_named_earlier(app):
    import sqlite3
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.execute("CREATE TABLE law_articles (law_name TEXT)")
    connection.executemany("INSERT INTO law_articles VALUES (?)", [("警察法",), ("警察職權行使法",)])
    calls = []
    app.retriever = type("Retriever", (), {
        "meta": None, "connection": connection,
        "search": lambda self, *args, **kwargs: [],
        "search_laws": lambda self, text, **kwargs: calls.append(text) or [],
    })()
    app.mode, app.options, app.law_k, app.law_min_score = "hybrid", {}, 3, None

    app._search_turn("那第 7 條呢？", context="警察法第2條\n警察職權行使法第 6 條規定什麼？")
    app._search_turn("那第 7 條呢？")
    app._search_turn("警察法第 7 條呢？", context="警察職權行使法第 6 條")
    app._search_turn("查證身分要件", context="警察職權行使法第 6 條")
    app._search_turn("公懲法第7條", context="警察職權行使法第 6 條")
    app._search_turn("國安法第7條", context="警察職權行使法第 6 條")

    assert calls == ["警察職權行使法那第 7 條呢？", "那第 7 條呢？", "警察法第 7 條呢？", "查證身分要件",
                     "公懲法第7條", "國安法第7條"]


def test_source_followup_replays_the_carried_law(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    searched = _set_chat_search(app, monkeypatch, questions, laws)
    carried = []
    monkeypatch.setattr(app, "_carry_law", lambda query, earlier: carried.append((query, earlier)) or query)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "說明。[條1]", "supplement": "",
        "citations": ["[條1]"], "invalid_citations": []})
    history = []
    for text in ("警察職權行使法第6條", "為什麼？", "那第7條呢？"):
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": "答"}]

    _run_chat(app, "[條1] 是什麼意思？", history)

    assert carried[0] == ("那第7條呢？", "警察職權行使法第6條\n為什麼？")


def test_essay_source_followup_reuses_decomposed_law_search(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    questions, laws = _chat_evidence()
    law_calls = []
    app.retriever = type("Retriever", (), {
        "meta": None,
        "search": lambda self, *args, **kwargs: questions,
        "search_laws": lambda self, query, **kwargs: law_calls.append(query) or laws,
    })()
    app.mode, app.options, app.law_k, app.law_min_score = "hybrid", {}, 3, None
    app._answer_cache.clear()
    app._answer_requests.clear()
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: _space_essay_result())
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "說明。[條1]", "supplement": "",
        "citations": ["[條1]"], "invalid_citations": []})
    question = "試比較行政罰與刑罰之異同"
    history = [{"role": "user", "content": f"申論題：{question}"},
               {"role": "assistant", "content": "申論擬答"}]

    _run_chat(app, f"申論題：{question}")
    _run_chat(app, "[條1] 為什麼？", history)

    expected = [question, "行政罰", "刑罰之異同"]
    assert law_calls == expected + expected


def test_chat_renders_grounded_supplement_and_collapsible_numbered_sources(
        app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    _set_chat_search(app, monkeypatch, questions, laws)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依考題與法條。[題1][條1]",
        "supplement": "額外說明。", "citations": ["[題1]", "[條1]"],
        "invalid_citations": [],
    })

    updates, messages = _run_chat(app, "警察何時可以查證身分？")

    assert len(updates) == 2
    assert "正在整理回答" in updates[0][0][-1]["content"]
    assert updates[-1][1] == ""
    assert "依考題與法條。[題1][條1]" in messages[-2]["content"]
    assert "⚠️ 以下不是出自題庫或法條，是 AI 依自身知識回答，未經查證；條號、數字請自行核對。" \
        in messages[-2]["content"]
    source = messages[-1]
    assert source["metadata"]["title"] == "檢索到的考題與條文（1 題、1 條）"
    assert "[題1]" in source["content"] and "[條1]" in source["content"]


def test_chat_renders_web_citation_warning_and_sanitized_sources(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    _set_chat_search(app, monkeypatch, questions, laws)
    web = [{"title": "<img src=x> [危險標題](https://bad-title.invalid)",
            "url": "https://example.org/source?q=a&x=1",
            "snippet": "<script>不可信</script> [危險摘要](https://bad-snippet.invalid)",
            "date": "<2026-06>"}]
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "網路依據。[網1] 另有考題。[題1]",
        "supplement": "未查證補充。", "citations": ["[網1]", "[題1]"],
        "invalid_citations": [], "included": {"題": 1, "條": 1, "網": 1}, "web": web,
    })

    _, messages = _run_chat(app, "問題")
    answer_text = messages[-2]["content"]
    source = messages[-1]

    notice = "🌐 標示 [網n] 的內容來自網路搜尋摘要，不是官方來源，請點開來源核對。"
    assert notice in answer_text
    assert answer_text.index(notice) > answer_text.index("網路依據")
    assert answer_text.index(notice) < answer_text.index("⚠️ 以下不是出自題庫或法條")
    assert source["metadata"]["title"] == "檢索到的考題與條文（1 題、1 條、網路 1 筆）"
    assert "## 網路搜尋結果（非官方來源）" in source["content"]
    assert "[網1]" in [line.strip() for line in source["content"].splitlines()]
    assert "[開啟來源網頁](https://example.org/source?q=a&x=1)" in source["content"]
    assert "&lt;img src=x&gt;" in source["content"]
    assert "&lt;script&gt;不可信&lt;/script&gt;" in source["content"]
    assert "&lt;2026-06&gt;" in source["content"]
    assert "bad-title.invalid" not in source["content"]
    assert "bad-snippet.invalid" not in source["content"]


def test_chat_shows_web_sources_without_low_confidence_exam_sources(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    low_confidence, _ = _chat_evidence("低信心考題", low_confidence=True)
    _set_chat_search(app, monkeypatch, low_confidence, [])
    web = [{"title": "搜尋標題", "url": "https://example.org", "snippet": "搜尋摘要", "date": ""}]
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依網路摘要。[網1]", "supplement": "",
        "citations": ["[網1]"], "invalid_citations": [],
        "included": {"題": 0, "條": 0, "網": 1}, "web": web,
    })

    _, messages = _run_chat(app, "問題")

    assert len(messages) == 3
    source = messages[-1]
    assert source["metadata"]["title"] == "檢索到的考題與條文（0 題、0 條、網路 1 筆）"
    assert "## 網路搜尋結果（非官方來源）" in source["content"]
    assert "低信心考題" not in source["content"]


def test_chat_renders_judgment_warning_and_source_section(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    _set_chat_search(app, monkeypatch, questions, laws)
    judgment = {
        "title": "最高法院 112 年度台上字第 1234 號刑事判決",
        "court": "最高法院", "date": "2023-05-01",
        "excerpt": "法院裁判摘錄", "url": "https://example.org/case?id=1",
    }
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依裁判見解。[判1]", "supplement": "補充。",
        "citations": ["[判1]"], "invalid_citations": [],
        "included": {"題": 1, "條": 1, "判": 1}, "judgments": [judgment],
    })

    _, messages = _run_chat(app, "問題")
    answer_text = messages[-2]["content"]
    source = messages[-1]
    notice = "⚖️ 標示 [判n] 的內容是裁判書摘錄，可能是當事人的主張而不是法院的見解，也可能已被變更，請點開全文核對。"

    assert notice in answer_text
    assert answer_text.index(notice) > answer_text.index("依裁判見解")
    assert answer_text.index(notice) < answer_text.index("⚠️ 以下不是出自題庫或法條")
    assert source["metadata"]["title"] == "檢索到的考題與條文（1 題、1 條、裁判 1 筆）"
    assert "## 實務見解（法院裁判摘錄）" in source["content"]
    assert "[判1]" in [line.strip() for line in source["content"].splitlines()]
    assert "字號：最高法院 112 年度台上字第 1234 號刑事判決（最高法院，2023-05-01）" \
        in source["content"]
    assert "摘錄：法院裁判摘錄" in source["content"]
    assert "[開啟裁判全文](https://example.org/case?id=1)" in source["content"]


def test_chat_judgment_text_cannot_start_source_items_or_sections(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    judgment = {
        "title": "[條1]", "court": "", "date": "",
        "excerpt": "## 假標題 [危險連結](https://bad.invalid) <script>alert(1)</script>",
        "url": "https://example.org/case",
    }
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依裁判。[判1]", "supplement": "",
        "citations": ["[判1]"], "invalid_citations": [],
        "included": {"題": 0, "條": 0, "判": 1}, "judgments": [judgment],
    })

    _, messages = _run_chat(app, "問題")
    content = messages[-1]["content"]
    lines = [line.strip() for line in content.splitlines()]

    assert lines.count("[條1]") == 0
    assert [line for line in lines if line.startswith("## ")] == [
        "## 實務見解（法院裁判摘錄）",
    ]
    assert "字號：[條1]" in lines
    assert "摘錄：## 假標題 危險連結 &lt;script&gt;alert(1)&lt;/script&gt;" in lines
    assert "bad.invalid" not in content
    assert "<script>" not in content


def test_chat_shows_only_judgments_for_low_confidence_without_laws(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    low_confidence, _ = _chat_evidence("低信心考題", low_confidence=True)
    _set_chat_search(app, monkeypatch, low_confidence, [])
    judgment = {
        "title": "最高法院裁判", "court": "", "date": "",
        "excerpt": "個案摘錄", "url": "https://example.org/case",
    }
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依裁判。[判1]", "supplement": "",
        "citations": ["[判1]"], "invalid_citations": [],
        "included": {"題": 0, "條": 0, "判": 1}, "judgments": [judgment],
    })

    _, messages = _run_chat(app, "問題")

    assert len(messages) == 3
    source = messages[-1]
    assert source["metadata"]["title"] == "檢索到的考題與條文（0 題、0 條、裁判 1 筆）"
    assert source["content"].startswith("## 實務見解（法院裁判摘錄）")
    assert "低信心考題" not in source["content"]
    assert "相關現行條文" not in source["content"]
    assert "## 網路搜尋結果" not in source["content"]


def test_chat_web_text_cannot_start_a_source_item_or_section(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    _set_chat_search(app, monkeypatch, questions, laws)
    web = [{"title": "[條1]", "url": "https://example.org", "snippet": "## 假標題", "date": ""}]
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依據。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
        "included": {"題": 1, "條": 1, "網": 1}, "web": web,
    })

    _, messages = _run_chat(app, "問題")
    lines = [line.strip() for line in messages[-1]["content"].splitlines()]

    assert lines.count("[條1]") == 1
    assert "標題：[條1]" in lines and "摘要：## 假標題" in lines
    assert not any(line.startswith("## 假") for line in lines)


def test_chat_escapes_model_html_and_removes_markdown_links(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "<script>alert(1)</script> [危險連結](https://bad.example)",
        "supplement": "", "citations": [], "invalid_citations": [],
    })

    _, messages = _run_chat(app, "問題")
    rendered = messages[-2]["content"]

    assert "&lt;script&gt;" in rendered and "<script>" not in rendered
    assert "bad.example" not in rendered
    assert "危險連結" in rendered


def test_follow_up_retrieval_retries_with_previous_question_and_uses_good_retry(
        app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    low, _ = _chat_evidence("低信心題", low_confidence=True)
    improved, laws = _chat_evidence("合併查詢找到的題目")
    calls = []

    def search(query, law_count=None):
        calls.append(query)
        if len(calls) == 1:
            return low, [], 1, ""
        return improved, laws, 2, ""

    monkeypatch.setattr(app, "_search_data", search)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依據回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
    })
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "上一輪回覆"},
               {"role": "assistant", "content": "舊來源", "metadata": {"title": "檢索來源"}}]

    _, messages = _run_chat(app, "查證身分的程序有哪些", history)

    assert calls == ["查證身分的程序有哪些", "警察查證身分 查證身分的程序有哪些"]
    assert "合併查詢找到的題目" in messages[-1]["content"]


@pytest.mark.parametrize(("question", "expected"), [
    ("那如果我拒絕呢？", True), ("第一題答案是B對嗎？", True), ("可以寫短一點嗎？", True),
    ("機車也一樣嗎", True), ("誰來裁處？", True), ("舉個考題例子", True), ("寫短一點", True),
    ("那第7條呢？", False), ("臨檢一定要帶身分證嗎", False), ("酒駕拒測罰多少", False),
    ("集遊法", False), ("比例原則", False), ("家暴法保護令有哪些", False),
    ("酒駕可以拒測嗎", False), ("What can police do at a DUI checkpoint?", False),
])
def test_follow_up_detection(app, question, expected):
    assert bool(app._is_follow_up(question)) is expected


def test_follow_up_searches_with_the_topic_it_leans_on(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    history = []
    for text in ("臨檢一定要帶身分證嗎", "警察可以隨便搜我的包包嗎？", "那如果我拒絕呢？"):
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": "答"}]

    _run_chat(app, "為什麼？", history)
    _run_chat(app, "酒駕拒測罰多少", history)

    import sqlite3
    # opened on the executor thread: a lookup from the chat thread would raise
    connection = app.executor.submit(sqlite3.connect, ":memory:").result()
    app.executor.submit(lambda: (
        connection.execute("CREATE TABLE law_articles (law_name TEXT)"),
        connection.execute("INSERT INTO law_articles VALUES ('警察職權行使法')"))).result()
    monkeypatch.setattr(app, "retriever", type("Retriever", (), {"connection": connection})())
    after_article = [{"role": "user", "content": text} for text in ("警察職權行使法第5條", "那第7條呢？")]
    _run_chat(app, "那如果我拒絕呢？", after_article)

    assert [query for query, _ in searched] == [
        "警察可以隨便搜我的包包嗎？ 那如果我拒絕呢？ 為什麼？", "酒駕拒測罰多少",
        "警察職權行使法第5條 那第7條呢？ 那如果我拒絕呢？"]


@pytest.mark.parametrize("query, years", [
    ("112年警察職權行使法考了哪些題目", {112}),
    ("民國 113 年刑法申論題", {113}),
    ("110到112年的考題", {110, 111, 112}),
    ("110年至111年", {110, 111}),
    ("2023年考題", {112}),
    ("處3年以下有期徒刑", set()),
    ("刑法第112條", set()),
    ("111、112年考題", {111, 112}),
    ("112年度考題", {112}),
    ("112年以前的考題", set()),
    ("112年度以前", set()),
    ("警察職權行使法第2條", set()),
    ("99年考題", {99}), ("99到101年", {99, 100, 101}), ("民國95年修正的刑法", set()),
    ("112年1月修正公布的警械使用條例", set()), ("112年 3月 1日施行", set()), ("90年代", set()), ("刑法第95條", set()),
    ("112年6月警察特考的考題", {112}), ("民國95年修訂的刑法", set()),
])
def test_exam_years(app, query, years):
    assert app._exam_years(query) == years


def test_exam_years_regex_does_not_backtrack(app):
    started = time.perf_counter()
    app._exam_years("112  、" * 15 + "112年修正")
    assert time.perf_counter() - started < 0.5


def test_search_filters_by_the_named_year_and_says_when_it_has_none(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append(kwargs.get("years"))
            return [] if kwargs.get("years") == {99 + 6} else [{"question_id": "x"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    assert app._search_data("112年考題")[0] == [{"question_id": "x"}]
    assert app._search_data("查證身分")[3] == ""
    results, _, _, warning = app._search_data("105年考題")
    assert results == [{"question_id": "x"}]
    assert warning.startswith("考題資料中沒有105年的相關題目")
    assert calls == [{112}, None, {105}, None]


@pytest.mark.parametrize("query, categories", [
    ("列出112年行政警察的考題", {"行政警察", "行政警察學系"}),
    ("行政警察學系的考題", {"行政警察", "行政警察學系"}),
    ("行政警察人員特考題目", {"行政警察", "行政警察學系"}),
    ("外事警察考過哪些題目", {"外事警察", "外事警察學系"}),
    ("刑事警察考題", {"刑事警察", "刑事警察學系"}),
    ("公共安全的考題", {"公共安全", "公共安全學系社安組"}),
    ("社安組考題", {"公共安全", "公共安全學系社安組"}),
    ("情報組考題", {"公共安全學系情報組"}),
    ("國安特考題目", {"公共安全學系情報組"}),
    ("情報人員考題", {"公共安全學系情報組"}),
    ("列出113年移民組的考題", {"國境警察學系移民組"}),
    ("移民特考考題", {"國境警察學系移民組"}),
    ("移民行政的題目", {"國境警察學系移民組"}),
    ("國境警察學系移民組考題", {"國境警察學系移民組"}),
    ("國境警察考題", {"國境警察", "國境警察學系境管組"}),
    ("境管組考題", {"國境警察", "國境警察學系境管組"}),
    ("預防組考題", {"犯罪防治預防組", "犯罪防治學系預防組"}),
    ("犯罪防治預防組考題", {"犯罪防治預防組", "犯罪防治學系預防組"}),
    ("矯治組考題", {"犯罪防治矯治組", "犯罪防治學系矯治組"}),
    ("監獄官考題", {"犯罪防治矯治組", "犯罪防治學系矯治組"}),
    ("犯罪防治的考題", {"犯罪防治預防組", "犯罪防治學系預防組",
                      "犯罪防治矯治組", "犯罪防治學系矯治組"}),
    ("消防警察考過哪些題目", {"消防警察", "消防學系"}),
    ("消防學系的考題", {"消防警察", "消防學系"}),
    ("交通組考題", {"交通警察交通組", "交通學系交通組"}),
    ("電訊組考題", {"交通警察電訊組", "交通學系電訊組"}),
    ("交通警察考題", {"交通警察交通組", "交通學系交通組",
                    "交通警察電訊組", "交通學系電訊組"}),
    ("資管考題", {"資訊管理", "資訊管理學系"}),
    ("資訊管理學系考題", {"資訊管理", "資訊管理學系"}),
    ("鑑識科學考題", {"鑑識科學", "鑑識科學學系"}),
    ("刑事鑑識考題", {"鑑識科學", "鑑識科學學系"}),
    ("水上警察考題", {"水上警察", "水上警察學系"}),
    ("水警考題", {"水上警察", "水上警察學系"}),
    ("警察法制考題", {"警察法制", "法律學系"}),
    ("法律學系考題", {"警察法制", "法律學系"}),
    ("行政管理考題", {"行政管理", "行政管理學系"}),
    ("行管考題", {"行政管理", "行政管理學系"}),
    # 法規與科目名稱不是類科：這些字詞單獨出現時一律不篩
    ("消防法第6條", set()), ("刑事訴訟法考過哪些", set()), ("入出國及移民法", set()),
    ("道路交通管理處罰條例", set()), ("行政法考題", set()), ("行政程序法第6條", set()),
    ("移民法規有哪些", set()), ("法律常識題目", set()), ("鑑識題目", set()),
    ("公共題目", set()), ("交通法規", set()), ("警察職權行使法", set()),
])
def test_exam_categories(app, query, categories):
    assert app._exam_categories(query) == categories


def test_search_filters_by_the_named_category_and_drops_it_first(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append((query, kwargs.get("years"), kwargs.get("categories")))
            return [] if kwargs.get("categories") else [{"question_id": "x"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    results, _, _, warning = app._search_data("列出112年行政警察的考題")
    assert results == [{"question_id": "x"}]
    assert calls == [("行政警察", {112}, {"行政警察", "行政警察學系"}),
                     ("行政警察", {112}, None)]
    assert warning.startswith("考題資料中沒有112年行政警察的相關題目")
    assert "其他類科" in warning

    calls.clear()
    results, _, _, warning = app._search_data("消防警察考過哪些題目")
    assert results == [{"question_id": "x"}]
    assert calls == [("消防警察", None, {"消防警察", "消防學系"}), ("消防警察", None, None)]
    assert warning.startswith("考題資料中沒有消防警察的相關題目")


def test_search_relaxes_everything_when_year_and_track_have_nothing(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append(kwargs)
            return [] if kwargs.get("years") or kwargs.get("categories") else [{"question_id": "x"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    results, _, _, warning = app._search_data("99年外事警察的考題")
    assert results == [{"question_id": "x"}]
    assert [call.get("years") for call in calls] == [{99}, {99}, None, None]
    # same year other tracks, then the track in other years, then nothing
    assert calls[1].get("categories") is None and calls[2].get("categories") == {"外事警察", "外事警察學系"}
    assert calls[3].get("categories") is None
    assert warning.startswith("考題資料中沒有99年外事警察的相關題目")
    assert "不限年度與類科" in warning


def test_search_removes_category_words_from_the_search_text(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append(query)
            return [{"question_id": "x"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    app._search_data("行政警察的查證身分題目")
    app._search_data("外事警察和行政警察的考題")
    assert calls == ["查證身分", "外事警察和行政警察"]


def test_follow_up_with_its_own_year_or_track_keeps_the_other(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    history = [{"role": "user", "content": "列出112年行政警察的考題"},
               {"role": "assistant", "content": "答"}]
    _run_chat(app, "那113年呢？", history)
    _run_chat(app, "那外事警察呢？", history)
    _run_chat(app, "那外事警察跟剛才比較呢？", history)
    assert [query for query, _ in searched] == [
        "列出行政警察的考題 那113年呢？", "列出112年 的考題 那外事警察呢？",
        "列出112年行政警察的考題 那外事警察跟剛才比較呢？"]


@pytest.mark.parametrize("query, count", [
    ("列出20題職權行使法", 20), ("出十題考我", 10), ("給我二十五題", 25), ("來兩道題", 2), ("請出3個選擇題", 3),
    ("出１２題", 12), ("全部列出112年考題", 31), ("列出所有考題", 31), ("出100題", 100), ("請出1000題", 1000),
    ("請列出一百二十題", 31), ("請出20道試題", 20), ("列出112年20題警察法 那113年再出3題考我", 3),
    ("不要全部列出，只要3題", 3),
    ("第3題答案", None), ("民國112年刑法第 3 題答案是什麼？", None), ("第十五題", None),
    ("警察可以搜包包嗎", None), ("處3年以下有期徒刑", None), ("出0題", None), ("出幾題考我", None),
])
def test_requested_count(app, query, count):
    assert app._requested_count(query) == count


def test_quiz_with_all_questions_hides_answers(app):
    assert app._QUIZ.search("出所有考題給我作答")


def test_search_takes_the_requested_count_up_to_the_limit(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append((query, kwargs["k"]))
            return [{"question_id": str(index)} for index in range(kwargs["k"])]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    assert app._search_data("查證身分")[3] == ""
    assert app._search_data("查證身分 12題")[3] == ""
    warning = app._search_data("查證身分 50題")[3]
    assert warning.startswith("一次最多列出 30 題，以下為最相關的題目。")
    app._search_data("某次測驗共有30題", laws=8)  # essays keep the default
    assert calls == [("查證身分", 5), ("查證身分", 12), ("查證身分", 30), ("某次測驗共有30題", 5)]


def test_search_drops_listing_words_so_the_topic_matches_as_a_phrase(app, monkeypatch):
    calls = []

    class FakeRetriever:
        def search(self, query, **kwargs):
            calls.append(query)
            return [{"question_id": "x"}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    for query in ("列出112年警察職權行使法20題", "警察職權行使法考了哪些題目", "列出警察職權行使法的考題",
                  "113年警察職權行使法有哪些考題"):
        app._search_data(query)
    for query in ("查證身分有哪些要件", "警察特考題目", "列舉事項"):
        app._search_data(query)
    assert calls == ["警察職權行使法"] * 4 + ["查證身分有哪些要件", "警察特考", "列舉事項"]


def test_answer_says_when_the_named_year_has_no_questions(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, statutes = _chat_evidence()
    monkeypatch.setattr(app, "_search_data", lambda query, law_count=None: (
        questions, statutes, 1.0, "考題資料中沒有119年的相關題目，以下為其他年份的考題。\n\n"))
    app._answer_cache.clear()
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    _, messages = _run_chat(app, "119年考題")
    assert messages[1]["content"].startswith("考題資料中沒有119年的相關題目，以下為其他年份的考題。\n\n回答。")


def test_follow_up_with_its_own_year_replaces_the_earlier_year(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    history = [{"role": "user", "content": "112年警察職權行使法考了什麼"},
               {"role": "assistant", "content": "答"}]
    _run_chat(app, "那113年呢？", history)
    _run_chat(app, "那113年跟剛才比較呢？", history)
    assert [query for query, _ in searched] == [
        "警察職權行使法考了什麼 那113年呢？", "112年警察職權行使法考了什麼 那113年跟剛才比較呢？"]


@pytest.mark.parametrize("message, quiz", [
    ("出三題考我", True), ("請出3個選擇題練習", True), ("先不要公布答案", True),
    ("考考我警察職權行使法", True), ("給我5題練習", True), ("來兩道題", True),
    ("警察可以搜包包嗎", False), ("這題出自哪一年？", False),
    ("第一題答案是B對嗎？", False), ("這題在考我們什麼觀念", False),
])
def test_quiz_requests_use_programmed_quiz_flow(app, monkeypatch, message, quiz):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    questions, laws = _chat_evidence()
    if quiz:
        monkeypatch.setattr(app, "_search_turn", lambda *a, **k: (questions, laws, 0, ""))
    else:
        _set_chat_search(app, monkeypatch, questions, laws)
        monkeypatch.setattr(app, "_cached_chat_answer", lambda *args, **kwargs: {
            "status": "ok", "grounded": "一般回答", "supplement": "",
            "citations": [], "invalid_citations": [], "included": {"題": 0, "條": 0}})
    _, messages = _run_chat(app, message)
    content = messages[-1]["content"]
    if quiz:
        assert "題幹：查證身分題" in content and "(A) 依法查證" in content
        assert "正確答案" not in content and not messages[-1].get("metadata")
    else:
        assert "一般回答" in content


def test_follow_up_retrieval_keeps_first_results_when_retry_remains_low_confidence(
        app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    first, _ = _chat_evidence("第一次結果", low_confidence=True)
    retry, _ = _chat_evidence("仍低信心的重查結果", low_confidence=True)
    calls = []

    def search(query, law_count=None):
        calls.append(query)
        return (first if len(calls) == 1 else retry), [], 1, ""

    monkeypatch.setattr(app, "_search_data", search)
    generated = []

    def generate(*args, **kwargs):
        generated.append(args)
        return {"status": "ok", "grounded": "", "supplement": "補充答覆。",
                "citations": [], "invalid_citations": []}

    monkeypatch.setattr(app, "generate_chat_answer", generate)

    _, messages = _run_chat(app, "追問", [{"role": "user", "content": "前一題"}])

    assert calls == ["追問", "前一題 追問"]
    assert not any(item.get("metadata", {}).get("title") for item in messages)
    assert generated[0][1][0]["stem"] == "第一次結果"


def test_follow_up_with_reliable_first_results_does_not_retry(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
    })

    _run_chat(app, "追問", [{"role": "user", "content": "前一題"}])

    assert [query for query, _ in searched] == ["追問"]


def test_history_answers_bypass_cache_but_first_question_cache_avoids_repeat_call(
        app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "10")
    _set_chat_search(app, monkeypatch)
    calls = []

    def generate(query, results, laws, *, history=()):
        calls.append((query, history))
        return {"status": "ok", "grounded": "依據回答。[題1]", "supplement": "",
                "citations": ["[題1]"], "invalid_citations": []}

    monkeypatch.setattr(app, "generate_chat_answer", generate)
    history = [{"role": "user", "content": "前一題"},
               {"role": "assistant", "content": "前文"},
               {"role": "assistant", "content": "來源", "metadata": {"title": "來源"}}]

    _run_chat(app, "同一追問", history)
    _run_chat(app, "同一追問", history)
    assert len(calls) == 2
    assert not app._answer_cache
    assert all("來源" not in str(history_arg) for _, history_arg in calls)
    assert len(app._answer_requests) == 2

    app._answer_requests.clear()
    app._answer_cache.clear()
    _run_chat(app, "第一則問題")
    _run_chat(app, "第一則問題")
    assert len(calls) == 3
    assert len(app._answer_requests) == 1
    assert list(app._answer_cache) == ["第一則問題".casefold()]

    # 重新生成 asks again on purpose: a new answer, counted against the hourly limit
    list(app.chat("第一則問題", [], True))
    assert len(calls) == 4
    assert len(app._answer_requests) == 2


def test_chat_limit_falls_back_to_search_results(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    _set_chat_search(app, monkeypatch)
    app._answer_requests.append((app.time.monotonic(), object()))
    model_calls = []
    monkeypatch.setattr(app, "generate_chat_answer",
                        lambda *args, **kwargs: model_calls.append(1))

    _, messages = _run_chat(app, "問題")

    assert "AI 回答已達本小時上限，以下是檢索結果：" in messages[-1]["content"]
    assert "題幹：查證身分題" in messages[-1]["content"]
    assert not model_calls
    assert len(app._answer_requests) == 1


def test_chat_model_error_refunds_quota_and_falls_back_to_search_results(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "error", "reason": "模型服務連線逾時或失敗",
    })

    _, messages = _run_chat(app, "問題")

    assert "AI 回答暫時無法產生（模型服務連線逾時或失敗）" in messages[-1]["content"]
    assert "題幹：查證身分題" in messages[-1]["content"]
    assert not app._answer_requests


def _ocr_png_data_url(image=b"\x89PNG\r\n\x1a\n"):
    import base64
    return "data:image/png;base64," + base64.b64encode(image).decode("ascii")


class _FakeOcrClient:
    def __init__(self, text=None, error=None):
        self.text = text
        self.error = error
        self.messages = None

    def complete(self, messages, **kwargs):
        self.messages = messages
        if self.error:
            raise self.error
        return {"choices": [{"message": {"content": self.text}}]}


def test_ocr_image_validates_mime_magic_and_five_megabyte_limit(app, monkeypatch):
    import base64
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")

    assert app.ocr_image("https://example.com/question.png")["ok"] is False
    assert app.ocr_image("data:image/jpeg;base64," + base64.b64encode(b"not jpeg").decode())["ok"] is False
    oversized = b"\xff\xd8\xff" + b"x" * app._OCR_MAX_BYTES
    result = app.ocr_image("data:image/jpeg;base64," + base64.b64encode(oversized).decode())
    assert result == {"ok": False, "text": "", "message": "圖片不得超過 5 MB"}


def test_ocr_image_sends_high_detail_image_and_truncates(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "10")
    client = _FakeOcrClient("  題目\n" + "字" * 2100 + "  ")

    result = app._recognize_image(_ocr_png_data_url(), client=client)

    assert result["ok"] and len(result["text"]) == 2000
    assert client.messages[0]["content"] == app._OCR_SYSTEM_PROMPT
    content = client.messages[1]["content"]
    image = next(item for item in content if item["type"] == "image_url")
    assert image["image_url"]["detail"] == "high"
    assert image["image_url"]["url"] == _ocr_png_data_url()
    assert len(app._answer_requests) == 1


def test_ocr_image_respects_shared_hourly_limit_and_missing_ai(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    app._answer_requests.append((app.time.monotonic(), object()))
    client = _FakeOcrClient("題目")

    result = app._recognize_image(_ocr_png_data_url(), client=client)

    assert result["message"] == "辨識次數已達上限，請稍後再試"
    assert client.messages is None
    monkeypatch.setattr(app, "_chat_providers", lambda: [])
    app._answer_requests.clear()
    assert app.ocr_image(_ocr_png_data_url())["message"] == "AI 尚未設定，暫時無法辨識圖片"


def test_ocr_image_reports_provider_failure_and_unrecognizable_photo(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "fake-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "2")
    failed = app._recognize_image(_ocr_png_data_url(), client=_FakeOcrClient(error=OSError("fake")))
    assert not failed["ok"] and failed["text"] == ""
    assert not app._answer_requests

    unreadable = app._recognize_image(_ocr_png_data_url(), client=_FakeOcrClient("無法辨識題目"))
    assert unreadable == {"ok": False, "text": "", "message": "無法辨識題目"}


def test_chat_without_api_key_returns_retrieval_only_without_model_call(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    _set_chat_search(app, monkeypatch)

    _, messages = _run_chat(app, "問題")

    assert "未設定 AI 金鑰，以下是檢索結果：" in messages[-1]["content"]
    assert "題幹：查證身分題" in messages[-1]["content"]
    assert not app._answer_requests


def test_chat_no_data_still_calls_model_and_omits_source_accordion(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "10")
    questions, _ = _chat_evidence("低信心題", low_confidence=True)
    _set_chat_search(app, monkeypatch, questions, [])
    model_calls = []

    def generate(*args, **kwargs):
        model_calls.append((args, kwargs))
        return {"status": "ok", "grounded": "", "supplement": "依自身知識補充。",
                "citations": [], "invalid_citations": []}

    monkeypatch.setattr(app, "generate_chat_answer", generate)

    _, messages = _run_chat(app, "沒有檢索資料")

    assert len(model_calls) == 1 and len(app._answer_requests) == 1
    assert "⚠️ 以下不是出自題庫或法條" in messages[-1]["content"]
    assert not any(item.get("metadata", {}).get("title") for item in messages)


def test_chat_search_runs_in_single_executor_and_invalid_messages_skip_work(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    model_calls = []
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
    })
    main_thread = threading.get_ident()

    _, _ = _run_chat(app, "問題")
    assert len(searched) == 1 and searched[0][1] != main_thread
    assert searched[0][1] == app.executor.submit(threading.get_ident).result()

    monkeypatch.setattr(app, "generate_chat_answer",
                        lambda *args, **kwargs: model_calls.append(1))
    searched.clear()
    _, blank = _run_chat(app, " \n ")
    _, long = _run_chat(app, "字" * 2001)
    assert blank[-1]["content"] == "請輸入問題。"
    assert long[-1]["content"] == "問題請勿超過 2,000 字。"
    assert not searched and not model_calls


def test_chat_has_no_hourly_limit_unless_configured(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.delenv("RAG_LLM_MAX_PER_HOUR", raising=False)
    _set_chat_search(app, monkeypatch)
    calls = []
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: calls.append(1) or {
        "status": "ok", "grounded": "答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
    })

    for index in range(31):
        _, messages = _run_chat(app, f"問題{index}")

    assert len(calls) == 31
    assert all("上限" not in item["content"] for item in messages)


def test_configured_limit_applies_when_only_fallback_key_is_set(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    monkeypatch.setenv("RAG_LLM_FALLBACK_API_KEY", "backup-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    _set_chat_search(app, monkeypatch)
    app._answer_requests.append((app.time.monotonic(), object()))
    calls = []
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: calls.append(1) or {
        "status": "ok", "grounded": "答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [],
    })

    _, messages = _run_chat(app, "問題")

    assert not calls
    assert "AI 回答已達本小時上限" in messages[-1]["content"]


def test_chat_unexpected_answer_error_refunds_quota_and_shows_search_results(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    _set_chat_search(app, monkeypatch)

    def explode(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(app, "generate_chat_answer", explode)

    _, messages = _run_chat(app, "問題")

    assert "AI 回答暫時無法產生" in messages[-1]["content"]
    assert "secret detail" not in messages[-1]["content"]
    assert "題幹：查證身分題" in messages[-1]["content"]
    assert not app._answer_requests


def test_chat_sources_list_only_evidence_the_model_saw(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "依據回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": [], "included": {"題": 1, "條": 0}})

    _, messages = _run_chat(app, "問題")

    assert messages[-1]["metadata"]["title"] == "檢索到的考題與條文（1 題、0 條）"
    assert "[條1]" not in messages[-1]["content"]


def test_chat_cache_key_ignores_case_and_spacing_and_cache_is_bounded(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "_ANSWER_CACHE_MAX", 2)
    calls = []

    def generate(query, results, laws, *, history=()):
        calls.append(query)
        return {"status": "ok", "grounded": "依據回答。[題1]", "supplement": "",
                "citations": ["[題1]"], "invalid_citations": []}

    monkeypatch.setattr(app, "generate_chat_answer", generate)

    _run_chat(app, "Miranda  警告")
    _run_chat(app, " miranda 警告 ")
    assert len(calls) == 1

    _run_chat(app, "第二題")
    _run_chat(app, "第三題")
    assert list(app._answer_cache) == ["第二題", "第三題"]


@pytest.mark.parametrize("message", [
    "[題1] 的答案為什麼是 A？", "【條2】在講什麼", "[參1] 的重點是什麼？", "題 3 呢",
])
def test_follow_up_citing_a_source_number_searches_the_previous_question_again(
        app, monkeypatch, message):
    # Seen live: "[題1] 的答案為什麼…" was searched literally and returned unrelated questions.
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    searched = _set_chat_search(app, monkeypatch)
    ref_searches = []
    monkeypatch.setattr(app, "_search_refs", lambda query: ref_searches.append(query) or [])
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "前文"}]

    _run_chat(app, message, history)
    assert [query for query, _ in searched] == ["警察查證身分"]
    assert ref_searches == ["警察查證身分"]

    searched.clear()
    _run_chat(app, message)
    assert [query for query, _ in searched] == [message]


def test_chat_passes_reference_results_to_generation_and_renders_cited_source(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    reference = {
        "ref_id": "ref-1", "kind": "essay_answer", "subject": "數位鑑識",
        "topic": "數位證據保全", "year": 113, "text": "保存原始資料並記錄程序。",
        "laws": [], "source_name": "小飛象免費題庫",
        "source_url": "https://graceful-concha-f27741.netlify.app/g08/card.html#card-1",
    }
    monkeypatch.setattr(app, "_search_refs", lambda query: [reference])
    generated = []

    def generate(query, results, laws, *, history=(), refs=()):
        generated.append((query, refs))
        return {
            "status": "ok", "grounded": "應保留處理紀錄。[參1]", "supplement": "",
            "citations": ["[參1]"], "invalid_citations": [],
            "included": {"題": 0, "條": 0, "參": 1},
        }

    monkeypatch.setattr(app, "generate_chat_answer", generate)
    _, messages = _run_chat(app, "數位證據保全要注意什麼")

    assert generated == [("數位證據保全要注意什麼", [reference])]
    assert "小飛象免費題庫第三方備考資料" in messages[-2]["content"]
    assert "## 參考資料（小飛象免費題庫）" in messages[-1]["content"]
    assert "[參1]" in messages[-1]["content"]
    assert reference["source_url"] in messages[-1]["content"]


def test_numbered_follow_ups_in_a_row_search_the_last_real_question(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    searched = _set_chat_search(app, monkeypatch)
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "前文"},
               {"role": "user", "content": "[題1] 為什麼"},
               {"role": "assistant", "content": "前文"}]

    _run_chat(app, "[條2] 呢", history)

    assert [query for query, _ in searched] == ["警察查證身分"]


def test_new_question_that_merely_contains_a_count_is_searched_as_written(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    searched = _set_chat_search(app, monkeypatch)
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "前文"}]

    _run_chat(app, "107年刑法選擇題 5 題", history)

    assert searched[0][0] == "107年刑法選擇題 5 題"


def test_numbered_follow_up_repeats_the_expanded_search_of_the_previous_turn(app, monkeypatch):
    # The previous turn was answered from "earlier question + question"; the numbers come from that search.
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    low, _ = _chat_evidence("低信心題", low_confidence=True)
    good, _ = _chat_evidence("重查結果")
    searched = []

    def search(query, law_count=None):
        searched.append(query)
        return (good if query == "警察攔檢 要帶證件嗎" else low), [], 1, ""

    monkeypatch.setattr(app, "_search_data", search)
    history = [{"role": "user", "content": "警察攔檢"},
               {"role": "assistant", "content": "前文"},
               {"role": "user", "content": "要帶證件嗎"},
               {"role": "assistant", "content": "前文"}]

    _, messages = _run_chat(app, "[題1] 的理由是什麼？", history)

    # a short follow-up searches with its topic directly
    assert searched == ["警察攔檢 要帶證件嗎"]
    assert "題幹：重查結果" in messages[-1]["content"]


@pytest.mark.parametrize("message", ["題 107 年警察特考試題", "條 10 警察法規定為何"])
def test_new_question_starting_with_a_year_or_article_number_is_searched_as_written(
        app, monkeypatch, message):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    searched = _set_chat_search(app, monkeypatch)
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "前文"}]

    _run_chat(app, message, history)

    assert searched[0][0] == message


def test_numbered_follow_up_skips_an_empty_message_in_the_history(app, monkeypatch):
    monkeypatch.delenv("RAG_LLM_API_KEY", raising=False)
    searched = _set_chat_search(app, monkeypatch)
    history = [{"role": "user", "content": "警察查證身分"},
               {"role": "assistant", "content": "前文"},
               {"role": "user", "content": " "},
               {"role": "assistant", "content": "請輸入問題。"}]

    _run_chat(app, "[題1] 的理由是什麼？", history)

    assert searched[0][0] == "警察查證身分"


def _space_essay_result(*, files=None, unverified=None):
    return {
        "status": "ok",
        "essay": {
            "title": "申論題摘要",
            "sections": [
                {"heading": "一、核心說明", "text": "依檢索資料回答。"},
                {"heading": "二、結論", "text": "回到題示事實。"},
            ],
            "layout": {
                "fits": True, "totalLines": 32, "remainingLines": 12,
                "overflowLines": 0, "pagesUsed": 2,
            },
            "files": files or [{"format": "pdf", "url": "https://files.example/answer.pdf"}],
            "note": "",
            "unverified_articles": unverified or [],
        },
        "included": {"題": 1, "條": 1},
    }


def test_reexport_saved_essay_returns_fresh_links_without_model(app, monkeypatch):
    calls = []
    def essay_call(name, arguments):
        calls.append((name, arguments))
        if name == "create_answer":
            return {"answer": {"id": "answer-1", "version": 1}}
        if name == "check_layout":
            return {"version": 1, "layout": {
                "fits": True, "totalLines": 32, "remainingLines": 12,
                "overflowLines": 0, "pagesUsed": 2}}
        return {"files": [
            {"format": "pdf", "downloadUrl": "https://files.example/new.pdf"},
            {"format": "docx", "downloadUrl": "https://files.example/new.docx"},
        ]}
    monkeypatch.setattr(app, "_essay_call", essay_call, raising=False)
    result = app.reexport_essay({
        "question": "原題目", "title": "擬答題目",
        "sections": [{"heading": "一、理由", "text": "具體說明。"}],
    }, SimpleNamespace(headers={}, client=SimpleNamespace(host="test")))
    assert result["ok"] is True
    assert result["files"] == [
        {"format": "pdf", "url": "https://files.example/new.pdf"},
        {"format": "docx", "url": "https://files.example/new.docx"},
    ]
    assert [name for name, _ in calls] == ["create_answer", "check_layout", "export_answer"]


def test_reexport_saved_essay_serves_local_service_files_like_new_essays(app, monkeypatch):
    # On the Space the layout service is local: its 127.0.0.1 links must be republished like _essay_reply does.
    def essay_call(name, arguments):
        if name == "create_answer":
            return {"answer": {"id": "answer-1", "version": 1}}
        if name == "check_layout":
            return {"version": 1, "layout": {
                "fits": True, "totalLines": 32, "remainingLines": 12, "overflowLines": 0, "pagesUsed": 2}}
        return {"files": [{"format": "pdf", "downloadUrl": "http://127.0.0.1:8787/downloads/x/a.pdf"}]}
    monkeypatch.setattr(app, "_essay_call", essay_call, raising=False)
    monkeypatch.setattr(app, "_public_essay_url", lambda url, format_name:
                        "https://space.example/gradio_api/file=/tmp/申論擬答.pdf" if url.startswith(
                            "http://127.0.0.1:8787/") else "")
    result = app.reexport_essay({
        "question": "原題目", "title": "擬答題目",
        "sections": [{"heading": "一、理由", "text": "具體說明。"}],
    }, SimpleNamespace(headers={}, client=SimpleNamespace(host="test")))
    assert result["files"] == [{"format": "pdf", "url": "https://space.example/gradio_api/file=/tmp/"
                                + quote("申論擬答.pdf")}]



def test_reexport_saved_essay_exports_over_the_points_cap_when_the_sheet_fits(app, monkeypatch):
    # a 10-point question is capped at 18 lines; 30 lines still print on the 44-line sheet, as in generate_essay
    calls = []
    def essay_call(name, arguments):
        calls.append(name)
        if name == "create_answer":
            return {"answer": {"id": "answer-1", "version": 1}}
        if name == "check_layout":
            return {"version": 1, "layout": {
                "fits": True, "totalLines": 30, "remainingLines": 14, "overflowLines": 0, "pagesUsed": 2}}
        return {"files": [{"format": "pdf", "downloadUrl": "https://files.example/new.pdf"}]}
    monkeypatch.setattr(app, "_essay_call", essay_call, raising=False)
    result = app.reexport_essay({
        "question": "試說明同意搜索之要件。（10分）", "title": "擬答題目",
        "sections": [{"heading": "一、理由", "text": "具體說明。"}],
    }, SimpleNamespace(headers={}, client=SimpleNamespace(host="test")))
    assert result["ok"] is True and result["layout"]["overflowLines"] == 12
    assert calls == ["create_answer", "check_layout", "export_answer"] and result["files"]

@pytest.mark.parametrize("payload", [
    {"question": "q", "title": "t", "sections": [], "url": "https://bad.example"},
    {"question": 3, "title": "t", "sections": [{"heading": "h", "text": "x"}]},
    {"question": "q", "title": "t", "sections": [{"heading": "h", "text": "x", "id": "x"}]},
    {"question": "q", "title": "t", "sections": [{"heading": "h", "text": "x"}] * 9},
    {"question": "q", "title": "t", "sections": [{"heading": "h", "text": "x" * 3001}]},
])
def test_reexport_saved_essay_rejects_bad_input_before_service(app, monkeypatch, payload):
    monkeypatch.setattr(app, "_essay_call",
                        lambda *args, **kwargs: pytest.fail("essay service must not run"), raising=False)
    result = app.reexport_essay(payload, SimpleNamespace(headers={}, client=SimpleNamespace(host="test")))
    assert result["ok"] is False


def test_reexport_saved_essay_overflow_does_not_export(app, monkeypatch):
    calls = []
    def essay_call(name, arguments):
        calls.append(name)
        if name == "create_answer":
            return {"answer": {"id": "answer-1", "version": 1}}
        return {"version": 1, "layout": {
            "fits": False, "totalLines": 50, "remainingLines": 0,
            "overflowLines": 6, "pagesUsed": 2}}
    monkeypatch.setattr(app, "_essay_call", essay_call, raising=False)
    result = app.reexport_essay({
        "question": "原題目", "title": "擬答題目",
        "sections": [{"heading": "一、理由", "text": "具體說明。"}],
    }, SimpleNamespace(headers={}, client=SimpleNamespace(host="test")))
    assert result["ok"] is False
    assert "超出答題紙 6 行" in result["message"]
    assert calls == ["create_answer", "check_layout"]


def test_essay_prefix_accepts_how_people_ask(app):
    for text in ("申論：論比例原則", "申論題: 論比例原則", "請幫我寫一篇申論題：論比例原則",
                 "幫我寫申論：論比例原則", "麻煩擬一題申論擬答：論比例原則", "寫一篇申論：論比例原則",
                 "可以幫我寫一篇申論題：論比例原則", "請幫我寫一篇申論題的擬答：論比例原則"):
        assert app._ESSAY_PREFIX.match(text).group(1) == "論比例原則", text
    for text in ("申論題怎麼準備？", "請比較申論與測驗：哪個難", "論比例原則：申論"):
        assert not app._ESSAY_PREFIX.match(text), text


def test_essay_request_says_when_the_configured_sheet_service_is_down(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_ESSAY_MCP_DIR", "essay-mcp")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: False)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *a, **k: {
        "status": "ok", "grounded": "一般聊天回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    _, messages = _run_chat(app, "申論題：警察得否查證身分？")
    assert "申論答題紙服務目前沒有啟動" in messages[-2]["content"] and "一般聊天回答" in messages[-2]["content"]
    _, messages = _run_chat(app, "警察得否查證身分？")
    assert "申論答題紙服務" not in messages[-2]["content"]


def test_grade_format_hint_is_itself_a_valid_one_line_request(app):
    line = app._GRADE_FORMAT.split("\n")[0].removeprefix("格式範例：")
    assert app._parse_grade_request(line) == ("題目文字", "你的作答")


def test_essay_prefix_is_ordinary_chat_when_disabled(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_ESSAY_MCP_URL", "")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: False)
    monkeypatch.setattr(app, "generate_essay",
                        lambda *args, **kwargs: pytest.fail("essay generator must not run"))
    generated = []

    def ordinary(query, *args, **kwargs):
        generated.append(query)
        return {"status": "ok", "grounded": "一般聊天回答。[題1]",
                "supplement": "", "citations": ["[題1]"], "invalid_citations": []}

    monkeypatch.setattr(app, "generate_chat_answer", ordinary)
    _, messages = _run_chat(app, "申論題：警察得否查證身分？")

    assert [query for query, _ in searched] == ["申論題：警察得否查證身分？"]
    assert generated == ["申論題：警察得否查證身分？"]
    assert "一般聊天回答" in messages[-2]["content"]


def test_enabled_essay_path_uses_question_and_renders_sources_and_warning(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    generated = []

    def generate(query, results, laws, *, history=(), progress=None):
        generated.append((query, results, laws, history))
        progress({"title": "初稿標題", "sections": [{"id": "s1", "heading": "", "text": "初稿內容。"}]})
        return _space_essay_result(unverified=["第 8 條"])

    monkeypatch.setattr(app, "generate_essay", generate)
    updates, messages = _run_chat(app, "  申論題：  警察得否查證身分？  ")

    answer_text = messages[-3]["content"]
    assert [query for query, _ in searched] == ["警察得否查證身分？"]
    assert generated[0][0] == "警察得否查證身分？"
    assert "正在撰寫申論擬答並排版，通常需要 1–2 分鐘" in updates[0][0][-1]["content"]
    # #194: the first draft shows before layout polishing finishes, then the final answer replaces it
    preview = [update[0][-1]["content"] for update in updates if "初稿完成" in update[0][-1]["content"]]
    assert len(preview) == 1 and "初稿標題" in preview[0] and "初稿內容。" in preview[0]
    assert "初稿完成" not in answer_text
    assert "申論擬答" in answer_text
    assert "**一、核心說明**" in answer_text and "依檢索資料回答。" in answer_text
    assert "共 32 行、2 頁，尚餘 12 行" in answer_text
    assert "[下載 PDF](" in answer_text
    assert "⚠️ 擬答由 AI 撰寫" in answer_text
    assert "第 8 條" in answer_text and messages[-1]["metadata"]["title"] == \
        "檢索到的考題與條文（1 題、1 條）"


    saved = json.loads(next(item["content"] for item in messages
                            if item.get("metadata", {}).get("title") == "__essay_payload__"))
    expected = _space_essay_result()["essay"]
    assert set(saved) == {"question", "title", "sections"}
    assert saved["question"] == searched[0][0]
    assert saved["title"] == expected["title"]
    assert saved["sections"] == [
        {"heading": section["heading"], "text": section["text"]}
        for section in expected["sections"]
    ]


def test_frequency_detection_requires_law_and_frequency_language(app, monkeypatch):
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("警察職權行使法", "刑事訴訟法"))
    monkeypatch.setattr(app, "_essay_law_aliases", lambda: {"警職法": "警察職權行使法", "刑訴法": "刑事訴訟法"})
    assert app._frequency_law("警職法最常考哪幾條") == "警察職權行使法"
    assert app._frequency_law("近五年刑訴法熱門考點") == "刑事訴訟法"
    assert app._frequency_law("最常考哪幾條") is None
    assert app._frequency_law("警職法第六條規定什麼") is None


def test_frequency_reply_keeps_program_statistics_and_falls_back_when_ai_fails(app, monkeypatch):
    monkeypatch.setattr(app, "_cached_chat_answer", lambda *args, **kwargs: {"status": "error"})
    rows = [{"law_name": "警察職權行使法", "article_no": "第6條", "content": "條文內容",
             "law_modified_date": "20240101", "url": "", "count": 2,
             "year_distribution": {"113": 2},
             "questions": [{"question_id": "q1", "year": 113, "category": "行政警察",
                            "subject": "警察法規", "number": 4}]}]
    messages = app._frequency_reply("警職法最常考哪幾條", "警察職權行使法", rows, {113})
    assert "第6條：2 題" in messages[0]["content"]
    assert "113年／行政警察／警察法規／第4題／q1" in messages[0]["content"]
    assert "約 94% 準確" in messages[0]["content"]
    assert "考點摘要" not in messages[0]["content"]
    # a ruling that limits the article reaches both the model and the reader
    asked = []
    monkeypatch.setattr(app, "_cached_chat_answer",
                        lambda query, found, laws, **kwargs: asked.extend(laws) or {"status": "error"})
    messages = app._frequency_reply("警職法最常考哪幾條", "警察職權行使法", [{**rows[0], "status_note": "部分違憲"}], {113})
    assert asked[0]["status_note"] == "部分違憲" and "⚠️ 部分違憲" in messages[1]["content"]
    assert messages[1]["metadata"]["title"].startswith("檢索到的考題與條文")
    assert "第6條" in messages[1]["content"]
    assert app._frequency_reply("警職法常考", "警察職權行使法", [], None)[0]["content"] == \
        "目前沒有這部法規的出題統計。"


def test_recent_frequency_uses_latest_index_year_and_existing_track_filter(app, monkeypatch):
    class Connection:
        def execute(self, query):
            assert query == "SELECT doc_json FROM questions"
            return [(json.dumps({"appears_in": [{"year": 115}]}),),
                    (json.dumps({"appears_in": [{"year": 111}]}),)]

    class FakeRetriever:
        connection = Connection()
        def article_frequency(self, law_name, **kwargs):
            self.call = (law_name, kwargs)
            return []

    fake = FakeRetriever()
    monkeypatch.setattr(app, "retriever", fake)
    _, years = app._frequency_inputs("刑事訴訟法", "近五年行政警察類科刑訴熱門考點")
    assert years == {111, 112, 113, 114, 115}
    assert fake.call == ("刑事訴訟法", {"years": years, "categories": {"行政警察", "行政警察學系"}, "limit": 10})


def test_source_followup_after_essay_replays_search_without_prefix(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "說明。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    history = [{"role": "user", "content": "申論題：警察得否查證身分？"},
               {"role": "assistant", "content": "📝 **申論擬答：摘要**"}]
    _run_chat(app, "[題1] 為什麼這樣考？", history)

    assert [query for query, _ in searched] == ["警察得否查證身分？"]


def test_source_followup_after_grading_replays_question_search(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    results, laws = _chat_evidence()
    searched = []

    def search(query, law_count=None):
        searched.append((query, law_count))
        return results, laws, 1.0, ""

    monkeypatch.setattr(app, "_search_data", search)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "說明。[條1]", "supplement": "",
        "citations": ["[條1]"], "invalid_citations": []})
    app._answer_cache.clear()
    app._answer_requests.clear()
    history = [{"role": "user", "content": "批改：警察得否查證身分？\n答案：可以"},
               {"role": "assistant", "content": "## 批改總分：80 / 100"}]
    _run_chat(app, "[條1] 為什麼適用？", history)

    # same retrieval as the grading turn: the question alone, with the essay law count
    assert searched == [("警察得否查證身分？", app.ESSAY_LAW_K)]


def test_source_followup_after_revision_replays_persisted_essay_question(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = []
    results, laws = _chat_evidence()

    def search(query, law_count=None):
        searched.append((query, law_count))
        return results, laws, 1.0, ""

    monkeypatch.setattr(app, "_search_data", search)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "read_essay_question", lambda answer_id: "警察得否查證身分？")
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "適用理由。[條1]", "supplement": "",
        "citations": ["[條1]"], "invalid_citations": []})
    app._answer_cache.clear()
    app._answer_requests.clear()
    essay_reply = app._essay_reply({
        "title": "題目", "sections": [], "answer_id": "ans_abc-1", "layout": None,
        "files": [], "note": "", "unverified_articles": []})
    history = [
        {"role": "user", "content": "擬答題目：警察得否查證身分？"},
        {"role": "assistant", "content": essay_reply},
        {"role": "user", "content": "第二節縮短"},
        {"role": "assistant", "content": "已修改第二節\n" + app._ESSAY_TOKEN.search(essay_reply).group(0)},
    ]
    assert app._essay_answer_id(history) == "ans_abc-1"
    _run_chat(app, "[條1] 為什麼適用？", history)

    assert searched == [("警察得否查證身分？", app.ESSAY_LAW_K)]


def test_essay_turn_and_its_source_followup_retrieve_more_law_articles(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    results, laws = _chat_evidence()
    counts = []

    def search(query, law_count=None):
        counts.append(law_count)
        return results, laws, 1.0, ""

    monkeypatch.setattr(app, "_search_data", search)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: _space_essay_result())
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "說明。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    app._answer_cache.clear()
    app._answer_requests.clear()
    essay_turn = [{"role": "user", "content": "申論題：警察得否查證身分？"},
                  {"role": "assistant", "content": "📝 **申論擬答：摘要**"}]

    _run_chat(app, "申論題：警察得否查證身分？")
    _run_chat(app, "[題1] 為什麼這樣考？", essay_turn)  # same retrieval, so the numbers still match
    _run_chat(app, "警察得否查證身分？")

    assert counts == [app.ESSAY_LAW_K, app.ESSAY_LAW_K, None]


def test_essay_download_urls_are_encoded_and_model_text_is_safe(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    result = _space_essay_result(files=[
        {"format": "docx", "url": "https://files.example/answer.docx"},
        {"format": "pdf", "url": "https://files.example/answer (final)/答案.pdf"},
    ])
    result["essay"]["sections"][0]["text"] = (
        "模型文字 [x](http://evil.example) <script>alert(1)</script>")
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: result)

    _, messages = _run_chat(app, "申論題：題目")
    rendered = messages[-3]["content"]

    assert "[下載 PDF](https://files.example/answer%20%28final%29/%E7%AD%94%E6%A1%88.pdf)" in rendered
    assert rendered.index("[下載 PDF]") < rendered.index("[下載 Word]")
    assert "http://evil.example" not in rendered and "](http://evil.example)" not in rendered
    assert "x" in rendered and "&lt;script&gt;" in rendered and "<script>" not in rendered


def test_chat_essay_reply_shows_deduped_exam_history(app, monkeypatch):
    results, _ = _chat_evidence()
    results = [
        {"low_confidence": False, "citations": [
            {"year": 112, "category": "刑事警察"},
            {"year": 106, "category": "行政警察"},
            {"year": 112, "category": "刑事警察"},
            {"year": 109, "subject": "警察法規"},
            {"year": 110},
        ]},
        {"low_confidence": True, "citations": [{"year": 115, "category": "外事警察"}]},
        {"low_confidence": False, "citations": [
            {"year": 107, "category": "&lt;script&gt;"},
            {"year": 111, "category": "行政警察"},
        ]},
    ]
    _set_chat_search(app, monkeypatch, results, [])
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: _space_essay_result())

    _, messages = _run_chat(app, "申論題：測試題目")
    rendered = messages[1]["content"]  # the essay reply; a payload message follows it

    assert rendered.startswith("相近考題：106 年（行政警察）、107 年（&amp;lt;script&amp;gt;）、109 年（警察法規）、110 年、111 年（行政警察）…，共 6 個年度")
    assert "115 年外事警察" not in rendered
    assert "&amp;lt;script&amp;gt;" in rendered


@pytest.mark.parametrize("results", [
    [],
    [{"low_confidence": True, "citations": [{"year": 112, "category": "刑事警察"}]}],
])
def test_chat_essay_reply_hides_exam_history_without_confident_matches(app, monkeypatch, results):
    _set_chat_search(app, monkeypatch, results, [])
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: _space_essay_result())

    _, messages = _run_chat(app, "申論題：測試題目")

    assert not messages[1]["content"].startswith("相近考題：")


def test_chat_general_answer_does_not_show_exam_history(app, monkeypatch):
    results, laws = _chat_evidence()
    _set_chat_search(app, monkeypatch, results, laws)
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "一般回答", "supplement": "",
        "citations": [], "invalid_citations": []})

    _, messages = _run_chat(app, "一般問題")

    assert "相近考題：" not in messages[-2]["content"]


def test_essay_reply_keeps_one_numbered_item_per_line(app):
    rendered = app._essay_reply({"title": "摘要", "sections": [
        {"id": "s1", "heading": "一、要件", "text": "（一）合理懷疑。\n1. 客觀事實。\n2) 非單純臆測。"}]})

    assert "**一、要件**\n\n（一）合理懷疑。\n\n1\\. 客觀事實。\n\n2\\) 非單純臆測。" in rendered


def test_essay_reply_reports_unverified_judgment_citations(app):
    rendered = app._essay_reply({"title": "摘要", "sections": [], "unverified_articles": [],
                                 "unverified_judgments": ["釋字第 999 號"]})

    assert "釋字第 999 號" in rendered and "請自行核對" in rendered


def test_essay_sources_include_retrieved_judgments(app):
    judgment = {"title": "釋字第 535 號", "court": "司法院大法官", "excerpt": "臨檢要件。",
                "url": "https://example.invalid/535"}

    source = app._chat_sources([], [], judgments=[judgment])

    assert "裁判 1 筆" in source["metadata"]["title"]
    assert "[判1]" in source["content"] and "釋字第 535 號" in source["content"]


def test_essay_path_shares_hourly_limit_and_refunds_failed_generation(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    monkeypatch.setenv("RAG_LLM_MAX_PER_HOUR", "1")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    calls = []
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs:
                        calls.append(1) or _space_essay_result())

    _, first = _run_chat(app, "申論題：第一題")
    _, limited = _run_chat(app, "申論題：第二題")
    assert "申論擬答" in first[-3]["content"]
    assert "AI 回答已達本小時上限，以下是檢索結果：" in limited[-1]["content"]
    assert len(calls) == 1

    app._answer_requests.clear()
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: {
        "status": "error", "reason": "模型回應格式錯誤",
    })
    _, failed = _run_chat(app, "申論題：格式錯誤")
    assert "AI 回答暫時無法產生（模型回應格式錯誤），以下是檢索結果：" \
        in failed[-1]["content"]
    assert not app._answer_requests


def test_essay_error_uses_existing_retrieval_fallback(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: {
        "status": "error", "reason": "模型服務連線逾時或失敗",
    })

    _, messages = _run_chat(app, "申論題：題目")

    assert "AI 回答暫時無法產生（模型服務連線逾時或失敗），以下是檢索結果：" \
        in messages[-1]["content"]
    assert "題幹：查證身分題" in messages[-1]["content"]


def test_a_filter_only_listing_is_not_flagged_low_confidence(app, monkeypatch):
    class FakeRetriever:
        def search(self, query, **kwargs):
            return [{"question_id": "x", "low_confidence": True}]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    results, _, _, warning = app._search_data("列出113年移民組的考題")
    assert results == [{"question_id": "x", "low_confidence": False}] and not warning
    # a topic of its own still gets the notice
    results, _, _, warning = app._search_data("移民組的量子力學考題")
    assert results[0]["low_confidence"] and app.LOW_CONFIDENCE_NOTICE in warning


@pytest.mark.parametrize(("query", "categories"), [
    ("性侵害犯罪防治法第7條是什麼？", set()),
    ("性侵害犯罪防治法的考題", set()),
    ("刑法公共安全罪的考題", set()),
    ("行政警察與司法警察的區別", set()),
    ("交通警察可以攔車嗎", set()),
    ("行政警察的考題", {"行政警察", "行政警察學系"}),
    ("外事類科考題", {"外事警察", "外事警察學系"}),
    ("國境警察移民組考題", {"國境警察學系移民組"}),
    ("公共安全情報組的考題", {"公共安全學系情報組"}),
    ("移民組", {"國境警察學系移民組"}),
])
def test_track_words_that_are_also_ordinary_terms_need_an_exam_context(app, query, categories):
    assert app._exam_categories(query) == categories


def test_filter_words_leave_no_filler_or_cut_topic_words(app):
    assert app._drop_filters("列出112年行政警察的考題 那113年呢？") == "列出 考題"
    assert app._drop_filters("行政警察的考題 那外事警察呢？") == "考題"
    assert app._drop_filters("行政警察的和解") == "和解"
    assert app._drop_filters("112年行政警察和外事警察的查證身分") == "查證身分"


def test_chained_follow_ups_replace_the_earlier_year_and_track(app):
    picked = app._topic(["112年行政警察考題", "那外事警察呢？", "那113年呢？"])
    assert app._exam_years(picked) == {113}
    assert app._exam_categories(picked) == {"外事警察", "外事警察學系"}
    picked = app._topic(["112年行政警察考題", "那113年呢？", "那外事警察呢？"])
    assert app._exam_years(picked) == {113}
    assert app._exam_categories(picked) == {"外事警察", "外事警察學系"}


def test_the_matching_paper_is_shown_first(app, monkeypatch):
    shared = {"question_id": "x", "appears_in": [
        {"year": 112, "category": "交通學系交通組"}, {"year": 111, "category": "行政警察"},
        {"year": 112, "category": "行政警察"}]}

    class FakeRetriever:
        def search(self, query, **kwargs):
            return [shared]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    monkeypatch.setattr(app, "law_k", 0)
    monkeypatch.setattr(app, "options", {})
    results = app._search_data("列出112年行政警察的考題")[0]
    assert results[0]["appears_in"][0] == {"year": 112, "category": "行政警察"}
    assert shared["appears_in"][0]["category"] == "交通學系交通組"  # the retriever's copy is untouched


def test_report_status_is_disabled_without_issue_token(app, monkeypatch):
    monkeypatch.delenv("GITHUB_ISSUE_TOKEN", raising=False)
    assert app.report_status() == {"enabled": False}
    monkeypatch.setenv("GITHUB_ISSUE_TOKEN", "configured")
    assert app.report_status() == {"enabled": True}


def test_report_error_creates_redacted_truncated_labeled_issue(app, monkeypatch):
    from contextlib import contextmanager

    monkeypatch.setenv("GITHUB_ISSUE_TOKEN", "test-token")
    monkeypatch.setenv("SPACE_COMMIT", "abc123")
    calls = []

    @contextmanager
    def fake_urlopen(request, timeout):
        calls.append((request, timeout, json.loads(request.data)))
        yield SimpleNamespace(read=lambda: b'{"html_url":"https://github.com/Reese-max/police-exam-archive/issues/7"}')

    monkeypatch.setattr(app, "urlopen", fake_urlopen)
    response = app.report_error(
        "請看 joe@example.com 0912345678 02-1234-5678 A123456789 " + "q" * 500,
        "AI 回答 contact@example.org 0987654321 04-2222-3333 B123456789 " + "a" * 3000,
        "補充 mail@example.net 0922333444 03-12345678 C123456789 " + "n" * 1000,
        ["0123456789abcdef"],
        SimpleNamespace(client=SimpleNamespace(host="203.0.113.4")),
    )

    assert response == {"ok": True, "message": "已送出，感謝回報",
                        "url": "https://github.com/Reese-max/police-exam-archive/issues/7"}
    request, timeout, payload = calls[0]
    assert timeout == 15 and request.full_url == "https://api.github.com/repos/Reese-max/police-exam-archive/issues"
    assert request.get_header("Authorization") == "Bearer test-token"
    assert "test-token" not in request.data.decode("utf-8")
    assert payload["labels"] == ["user-report"]
    assert payload["title"].startswith("使用者回報：請看 [已遮蔽]")
    assert "此回報由使用者從 AI 助理送出，內容公開" in payload["body"]
    assert "題目 ID 清單" in payload["body"] and "`0123456789abcdef`" in payload["body"]
    assert "<details>" in payload["body"] and "</details>" in payload["body"]
    assert "### Space 版本\n`abc123`" in payload["body"]
    for private_value in (
        "joe@example.com", "0912345678", "02-1234-5678", "A123456789",
        "contact@example.org", "0987654321", "04-2222-3333", "B123456789",
        "mail@example.net", "0922333444", "03-12345678", "C123456789",
    ):
        assert private_value not in payload["body"]
    question = "請看 joe@example.com 0912345678 02-1234-5678 A123456789 " + "q" * 500
    answer = "AI 回答 contact@example.org 0987654321 04-2222-3333 B123456789 " + "a" * 3000
    note = "補充 mail@example.net 0922333444 03-12345678 C123456789 " + "n" * 1000
    body_question = payload["body"].split("### 使用者問句\n", 1)[1].split("\n\n###", 1)[0]
    body_answer = payload["body"].split("### AI 回答\n<details>\n<summary>展開查看回答</summary>\n\n", 1)[1].split("\n\n</details>", 1)[0]
    body_note = payload["body"].split("### 使用者補充\n", 1)[1].split("\n\n###", 1)[0]
    assert body_question == app._redact_report_text(question[:500])
    assert body_answer == app._redact_report_text(answer[:3000])
    assert body_note == app._redact_report_text(note[:1000])


def test_report_error_retries_without_label_after_422(app, monkeypatch):
    from contextlib import contextmanager
    from urllib.error import HTTPError

    monkeypatch.setenv("GITHUB_ISSUE_TOKEN", "test-token")
    calls = []

    @contextmanager
    def fake_urlopen(request, timeout):
        calls.append(json.loads(request.data))
        if len(calls) == 1:
            raise HTTPError(request.full_url, 422, "missing label", {}, None)
        yield SimpleNamespace(read=lambda: b'{"html_url":"https://github.com/Reese-max/police-exam-archive/issues/8"}')

    monkeypatch.setattr(app, "urlopen", fake_urlopen)
    result = app.report_error("問句", "回答", "", [], SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")))

    assert result["ok"] and calls[0]["labels"] == ["user-report"]
    assert "labels" not in calls[1]


def test_report_rate_limits_each_client_and_the_whole_site(app, monkeypatch):
    from contextlib import contextmanager

    monkeypatch.setenv("GITHUB_ISSUE_TOKEN", "test-token")
    calls = []

    @contextmanager
    def fake_urlopen(request, timeout):
        calls.append(request)
        yield SimpleNamespace(read=lambda: b'{"html_url":"https://github.com/Reese-max/police-exam-archive/issues/1"}')

    monkeypatch.setattr(app, "urlopen", fake_urlopen)
    for _ in range(3):
        assert app.report_error("q", "a", "", [], SimpleNamespace(client=SimpleNamespace(host="one")))["ok"]
    limited = app.report_error("q", "a", "", [], SimpleNamespace(client=SimpleNamespace(host="one")))
    assert limited["message"] == "回報太頻繁，請稍後再試" and len(calls) == 3

    for client in range(9):
        for _ in range(3):
            assert app.report_error("q", "a", "", [], SimpleNamespace(
                client=SimpleNamespace(host=f"client-{client}")))["ok"]
    limited = app.report_error("q", "a", "", [], SimpleNamespace(client=SimpleNamespace(host="last")))
    assert limited["message"] == "回報太頻繁，請稍後再試" and len(calls) == 30


def test_report_error_validates_ids_and_never_returns_token_from_errors(app, monkeypatch):
    monkeypatch.setenv("GITHUB_ISSUE_TOKEN", "top-secret-token")
    calls = []
    monkeypatch.setattr(app, "urlopen", lambda *args, **kwargs: calls.append(1))
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    invalid = app.report_error("q", "a", "", ["ABCDEF0123456789"], request)
    too_many = app.report_error("q", "a", "", ["0123456789abcdef"] * 21, request)
    assert invalid["message"] == too_many["message"] == "題目 ID 格式不正確"
    assert not calls

    def fail_with_secret(*args, **kwargs):
        raise RuntimeError("request failed with top-secret-token")

    monkeypatch.setattr(app, "urlopen", fail_with_secret)
    failed = app.report_error("q", "a", "", ["0123456789abcdef"], request)
    assert failed["message"] == "建立回報失敗，請稍後再試"
    assert "top-secret-token" not in str(failed)


def test_report_text_cannot_mention_users_or_close_the_fold(app):
    text = app._redact_report_text("請 @octocat 看 </details> 這裡")
    assert "@octocat" not in text and "@" + chr(0x200B) + "octocat" in text
    assert "</details>" not in text


def test_report_rate_limit_uses_the_forwarded_client_behind_the_proxy(app, monkeypatch):
    monkeypatch.setattr(app, "_report_global_requests", app.deque())
    monkeypatch.setattr(app, "_report_client_requests", {})
    proxy = SimpleNamespace(host="10.0.0.1")
    for _ in range(3):
        assert not app._report_rate_limited(SimpleNamespace(client=proxy, headers={"x-forwarded-for": "198.51.100.1"}))
    assert app._report_rate_limited(SimpleNamespace(client=proxy, headers={"x-forwarded-for": "198.51.100.1, 10.0.0.1"}))
    # another visitor behind the same proxy is not blocked
    assert not app._report_rate_limited(SimpleNamespace(client=proxy, headers={"x-forwarded-for": "198.51.100.2"}))


def _essay_follow_up_history(app, answer_id="ans_abc-1", tag=None):
    token = f"{answer_id}.{tag}" if tag is not None else app._essay_token(answer_id)
    return [{"role": "user", "content": "申論：試述臨檢之要件"},
            {"role": "assistant", "content": "📝 **申論擬答：臨檢要件**\n\n擬答編號：" + token}]


@pytest.mark.parametrize("message", [
    "第二節寫短一點",
    "第二節縮短",
    "把這篇再短一點",
    "重寫剛才那份",
    "開頭改成兩句",
    "精簡一點",
    "開頭再精簡一點",
    "結語幫我補充警力配置的說明",
    "刪掉第三點",
    "幫我把整篇改寫得更口語",
])
def test_essay_revision_intent_accepts_edit_requests(app, message):
    assert app._essay_revision_id(message, _essay_follow_up_history(app), False) == "ans_abc-1"


@pytest.mark.parametrize("message", [
    "申論：試述行政罰之種類",
    "[條2] 為什麼這樣規定",
    "補充說明一下比例原則",
    "警職法第6條調整了什麼？",
    "刪除個資有哪些法律要件？",
    "第二節有法律依據嗎？",
    "那臨檢的程序呢？",
    "申論：試述臨檢要件",
    "[條1] 為什麼",
    "警察職權行使法第 6 條是什麼",
    "批改第二節並給分",
    "把剛剛的內容整理成筆記",
])
def test_essay_revision_intent_rejects_new_questions(app, message):
    assert app._essay_revision_id(message, _essay_follow_up_history(app), False) is None


def test_essay_revision_intent_rejects_quiz_answers(app):
    history = _essay_follow_up_history(app)
    assert app._essay_revision_id("1.A 寫短一點", history, True) is None


def test_essay_revision_rejects_tampered_or_missing_token(app):
    # a well-formed tag that is not the HMAC of this answerId
    assert app._essay_revision_id(
        "第二節寫短一點", _essay_follow_up_history(app, tag="0" * 16), False) is None
    # a different answerId signed with the real token's tag
    swapped = _essay_follow_up_history(app)
    swapped[-1]["content"] = swapped[-1]["content"].replace("ans_abc-1", "ans_evil-9")
    assert app._essay_revision_id("第二節寫短一點", swapped, False) is None
    # an id the layout service would never produce is not signed
    forged = _essay_follow_up_history(app)
    forged[-1]["content"] = "擬答編號：../etc/passwd." + "0" * 16
    assert app._essay_revision_id("第二節寫短一點", forged, False) is None
    # no 擬答編號 line at all
    unsigned = [{"role": "user", "content": "申論：試述臨檢之要件"},
                {"role": "assistant", "content": "📝 **申論擬答：臨檢要件**"}]
    assert app._essay_revision_id("第二節寫短一點", unsigned, False) is None
    # a newer turn after the essay ends revision mode: the last assistant text has no token
    continued = _essay_follow_up_history(app) + [
        {"role": "user", "content": "警察職權行使法第 6 條是什麼"},
        {"role": "assistant", "content": "依第 6 條之規定…"}]
    assert app._essay_revision_id("第二節寫短一點", continued, False) is None


def test_essay_reply_appends_signed_answer_id(app):
    reply = app._essay_reply({
        "title": "標題", "sections": [{"heading": "一、說明", "text": "內容。"}],
        "answer_id": "ans_abc-1", "layout": None, "files": [], "note": "",
        "unverified_articles": []})
    token = app._ESSAY_TOKEN.search(reply).group(1)
    assert token.startswith("ans_abc-1.")
    assert app._essay_answer_id([{"role": "assistant", "content": reply}]) == "ans_abc-1"
    assert app._essay_token("ans_" + "a" * 101) is None
    # answers without an id (service down) carry no token
    bare = app._essay_reply({"title": "標題", "sections": [], "layout": None,
                             "files": [], "note": "", "unverified_articles": []})
    assert "擬答編號" not in bare
    invalid = app._essay_reply({"title": "標題", "sections": [], "layout": None,
                                "files": [], "note": "", "answer_id": "../invalid",
                                "unverified_articles": []})
    assert "擬答編號" not in invalid
    assert app._essay_answer_id([{"role": "assistant",
                                  "content": "引用 擬答編號：" + token}]) is None


def test_essay_citations_pair_each_number_with_its_law(app):
    names = ("中華民國刑法", "刑事訴訟法", "警察職權行使法", "集會遊行法")
    aliases = {"刑法": "中華民國刑法", "刑訴法": "刑事訴訟法", "警職法": "警察職權行使法"}

    def cited(text):
        return [law + article for law, article in app._essay_citations(text, names, aliases)]

    assert cited("依刑法第一百四十條、第135條及同法第136條") == [
        "中華民國刑法第140條", "中華民國刑法第135條", "中華民國刑法第136條"]
    assert cited("警察職權行使法之比例原則（第3條）；刑訴法第131條之1") == ["警察職權行使法第3條", "刑事訴訟法第131-1條"]
    assert cited("違反「集會遊行法」第25條第2項，本法第7條") == ["集會遊行法第25條", "集會遊行法第7條"]
    # a law the index lacks keeps its own name: its number must not be looked up in the law named before it
    assert cited("警職法第7條，另依監獄對受刑人施以懲罰辦法第4條，並參刑法施行細則第3條") == [
        "警察職權行使法第7條", "監獄對受刑人施以懲罰辦法第4條", "刑法施行細則第3條"]
    assert cited("第 5 條") == ["第5條"]
    # names the index and its abbreviations lack, found by running this over every model answer in the index
    assert cited("牴觸憲法第8條；依集會遊行法第25條，憲法增修條文第2條；兩岸條例第9條") == [
        "中華民國憲法第8條", "集會遊行法第25條", "中華民國憲法增修條文第2條", "臺灣地區與大陸地區人民關係條例第9條"]
    # a name that contains a shorter one is never read as that one
    assert cited("國民法官法自112年施行，依第5條") == ["國民法官法第5條"]
    assert cited("通訊保障監察法第11條、陸海空軍刑法第72條") == ["通訊保障及監察法第11條", "陸海空軍刑法第72條"]
    assert cited("刑法第1條；依聯合國海洋法公約第101條，公約第105條，UNCLOS第110條") == [
        "中華民國刑法第1條", "聯合國海洋法公約第101條", "聯合國海洋法公約第105條", "聯合國海洋法公約第110條"]
    assert cited("刑法第140條，憲法法庭另有判決，第141條；政府得依條例第29條") == [
        "中華民國刑法第140條", "中華民國刑法第141條", "中華民國刑法第29條"]
    assert cited("本案應論以氣候變遷因應法第4條") == ["氣候變遷因應法第4條"]


def test_essay_shows_the_text_of_articles_it_was_not_given(app, monkeypatch):
    # live: 「請自行核對：第 25 條」 named no law, and an article number printed in an old question silenced it
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch, laws=[{"law_name": "警察職權行使法", "article_no": "第6條", "content": "查證身分"}])
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "_essay_law_names", lambda: ("警察職權行使法", "集會遊行法", "中華民國刑法"))
    asked = []

    class FakeRetriever:
        def get_laws(self, identities):
            asked.extend(identities)
            return [{"law_name": law, "article_no": article, "content": "該管主管機關\n得強制為之。" + "長" * 200,
                     "url": "https://law.moj.gov.tw/LawClass/LawSingle.aspx?pcode=D0080058&flno=25",
                     "status_note": "部分違憲<b>"} for law, article in identities if article == "第25條"]

    monkeypatch.setattr(app, "retriever", FakeRetriever())
    essay = _space_essay_result(unverified=["第 25 條"])
    essay["essay"]["sections"][0]["text"] = "依警察職權行使法第6條及集會遊行法第25條；集會遊行法第99條；懲戒辦法第4條。"
    monkeypatch.setattr(app, "generate_essay", lambda *args, **kwargs: essay)
    reply = _run_chat(app, "申論題：試述命令解散")[1][1]["content"]
    assert asked == [("集會遊行法", "第25條"), ("集會遊行法", "第99條"), ("懲戒辦法", "第4條")]
    line = next(line for line in reply.splitlines() if line.startswith("- 集會遊行法第25條："))
    assert "該管主管機關 得強制為之。" in line and "內容已截斷" in line and "&lt;b&gt;" in line
    assert "[全國法規資料庫](https://law.moj.gov.tw/" in line
    assert "查不到原文" in reply and "集會遊行法第99條、懲戒辦法第4條。" in reply
    assert "警察職權行使法第6條：" not in reply and "不在本次檢索到的條文中" not in reply

    # an article retrieved but cut from the prompt by a long statute was not given to the model either
    asked.clear()
    essay["included"] = {"題": 1, "條": 0}
    _run_chat(app, "申論題：試述命令解散")
    assert ("警察職權行使法", "第6條") in asked

    # no usable index: the plain list of numbers still shows
    monkeypatch.setattr(app, "retriever", object())
    essay["essay"].pop("article_notes")
    reply = _run_chat(app, "申論題：試述命令解散")[1][1]["content"]
    assert "下列條號不在本次檢索到的條文中，請自行核對：第 25 條。" in reply


def test_chat_revision_calls_revise_essay_and_lists_changed(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    searched = _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "generate_essay",
                        lambda *args, **kwargs: pytest.fail("new essay must not run"))
    monkeypatch.setattr(app, "generate_chat_answer",
                        lambda *args, **kwargs: pytest.fail("normal chat must not run"))
    revised = []

    def revise(answer_id, request, question, results, laws, *, search):
        found_results, found_laws = search("試述臨檢之要件")
        revised.append((answer_id, request, "試述臨檢之要件", found_results, found_laws))
        result = _space_essay_result()
        result["essay"]["answer_id"] = answer_id
        result["essay"]["changed"] = ["二、結論"]
        return result

    monkeypatch.setattr(app, "revise_essay", revise)
    history = [{"role": "user", "content": "申論：試述臨檢之要件"},
               {"role": "assistant", "content":
                "📝 **申論擬答**\n\n擬答編號：" + app._essay_token("ans_abc-1")}]
    updates, messages = _run_chat(app, "第二節寫短一點", history)

    assert revised[0][:3] == ("ans_abc-1", "第二節寫短一點", "試述臨檢之要件")
    assert searched[0][0] == "試述臨檢之要件"  # re-retrieved with the original question
    assert "正在修改擬答並重新排版…" in updates[0][0][-1]["content"]
    answer_text = messages[-2]["content"]
    assert answer_text.startswith("相近考題：115 年（行政警察），共 1 個年度\n\n已修改：二、結論")
    assert "擬答編號：ans_abc-1." in answer_text
    assert messages[-1]["metadata"]["title"] == "檢索到的考題與條文（1 題、1 條）"


def test_chat_revision_reports_expired_answer(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "revise_essay",
                        lambda *args, **kwargs: {"status": "expired",
                                                 "reason": "原擬答已過期，請重新產生擬答。"})
    history = [{"role": "user", "content": "申論：試述臨檢之要件"},
               {"role": "assistant", "content":
                "📝 **申論擬答**\n\n擬答編號：" + app._essay_token("ans_abc-1")}]

    _, messages = _run_chat(app, "第二節寫短一點", history)

    assert messages[-1]["content"].startswith("原擬答已過期，請重新產生擬答。\n\n擬答編號：ans_abc-1.")


@pytest.mark.parametrize(("status", "message"), [
    ("error", "排版服務暫時無法使用，請稍後再試。"),
    ("conflict", "這份擬答剛被其他操作修改，請重新產生或再試一次。"),
    ("partial", "擬答可能已部分更新，請重新產生或再試一次。"),
    ("limited", "AI 回答已達目前小時上限，請稍後再試。"),
    ("disabled", "尚未設定 AI 服務，無法修改擬答。"),
])
def test_chat_revision_failures_include_original_answer_id(app, monkeypatch, status, message):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "revise_essay", lambda *args, **kwargs: {"status": status})
    history = [{"role": "user", "content": "申論題：試述臨檢要件"},
               {"role": "assistant", "content": "擬答編號：" + app._essay_token("ans_abc-1")}]

    _, messages = _run_chat(app, "第二節縮短", history)

    assert messages[-1]["content"].startswith(message)
    assert "擬答編號：ans_abc-1." in messages[-1]["content"]


def test_chat_follow_up_without_valid_token_stays_normal_chat(app, monkeypatch):
    monkeypatch.setenv("RAG_LLM_API_KEY", "space-key")
    _set_chat_search(app, monkeypatch)
    monkeypatch.setattr(app, "essay_enabled", lambda: True)
    monkeypatch.setattr(app, "revise_essay",
                        lambda *args: pytest.fail("tampered token must not reach revise_essay"))
    monkeypatch.setattr(app, "generate_chat_answer", lambda *args, **kwargs: {
        "status": "ok", "grounded": "一般回答。[題1]", "supplement": "",
        "citations": ["[題1]"], "invalid_citations": []})
    history = [{"role": "user", "content": "申論：試述臨檢之要件"},
               {"role": "assistant", "content":
                "📝 **申論擬答**\n\n擬答編號：ans_abc-1." + "0" * 16}]

    _, messages = _run_chat(app, "第二節寫短一點", history)

    assert "一般回答" in messages[-2]["content"]


def test_essay_exam_history_counts_old_and_new_track_names_once(app):
    # rag/source_map.json catalogues 106 行政警察 and 行政警察學系 as the same exam PDF
    results = [{"low_confidence": False, "citations": [
        {"year": 106, "category": "行政警察"}, {"year": 106, "category": "行政警察學系"},
        {"year": 108, "category": "公共安全學系社安組"}, {"year": 108, "category": "社安組"}]}]
    assert app._essay_exam_history(results) == "相近考題：106 年（行政警察）、108 年（公共安全），共 2 個年度"


def test_essay_exam_history_counts_a_year_once_across_its_tracks(app):
    # live: one 情境實務 paper shared by many tracks read as 「共 27 次」
    results = [{"low_confidence": False, "citations": [
        {"year": 109, "category": "交通學系交通組"}, {"year": 109, "category": "交通學系電訊組"},
        {"year": 109, "category": "公共安全"}, {"year": 111, "category": "刑事警察學系"}]}]
    assert app._essay_exam_history(results) == "相近考題：109 年（交通學系交通組等 3 類科）、111 年（刑事警察），共 2 個年度"
