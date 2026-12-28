import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/rag"))
import eval_assistant  # noqa: E402


def test_readable_names_each_article_and_drops_other_markers():
    text, laws = eval_assistant.readable([
        {"role": "user", "content": "問題"},
        {"role": "assistant", "content": "警察得查證身分[條2][題1]。"},
        {"role": "assistant", "metadata": {"title": "檢索到的考題與條文"}, "content":
            "## 相關現行條文  \n  \n[條1]  \n  \n警察職權行使法 第29條（法規最後修正：民國100年4月27日）  \n"
            "[條2]  \n  \n警察職權行使法 第6條（法規最後修正：民國100年4月27日）"}])
    assert text == "警察得查證身分（警察職權行使法第6條）。"
    assert laws == ["警察職權行使法第29條", "警察職權行使法第6條"]


def test_score_counts_articles_and_alternative_wordings():
    item = {"id": "x", "kind": "general", "key_points": ["3小時|三小時", "異議"],
            "must_cite": [{"law": "警察職權行使法", "article": "第6條"}, {"law": "刑事訴訟法", "article": "第88-1條"}]}
    row = eval_assistant.score(item, [{"answer": "依警察職權行使法第6條，不得逾 三小時。", "seconds": 5}])
    assert (row["cited"], row["must_cite"], row["points"], row["key_points"]) == (1, 2, 1, 2)
    assert row["missed"] == ["刑事訴訟法第88-1條"]


def test_every_article_the_set_asks_for_is_in_the_statutes():
    root = Path(__file__).resolve().parents[1] / "rag"
    items = [json.loads(line) for line in (root / "assistant_eval_set.jsonl").read_text(encoding="utf-8").splitlines()]
    laws = {(law["law_name"], law["article_no"]) for law in map(
        json.loads, (root / "laws.jsonl").read_text(encoding="utf-8").splitlines())}
    assert len({item["id"] for item in items}) == len(items) == 20
    assert all((entry["law"], entry["article"]) in laws for item in items for entry in item["must_cite"])
