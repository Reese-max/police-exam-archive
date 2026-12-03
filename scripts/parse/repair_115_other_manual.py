#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修復 115 年移民／國安／監獄官考卷中無法靠通用規則處理的解析問題。

考選部 115 年部分考卷的題號以無 ToUnicode 的字型繪製（題號不存在於
文字層），或題幹內「第 N 條」「N 號」被換行切開，導致：

1. 監獄官「國文（作文與測驗）」測驗題整段沒有題號，10 題選擇全數
   未被辨識 → 以連續 (A)–(D) 選項列依序重建題號 1–10。
2. 移民「行政法」申論題一/二題號同樣不可見，題幹內「第 9 條」切行
   被誤判為選擇題 9 → 移除幽靈題、從 PDF 重建申論題一、二。
3. 「入出國及移民法規」第 6 題題幹在「第 15 條」處切行，「15 條
   規定…」被誤判為第 15 題並吃掉第 6 題選項，真正的第 15 題消失
   → 選項歸還第 6 題、補回第 15 題。
4. 「資料庫應用」「刑法與少年事件處理法」「外國文(英文兼試移民
   專業英文)」各有一筆題幹內數字（地址 99 號、少年 3 人、250
   words）切行被誤判為選擇題 → 併回原本申論題題幹。

每個修正都帶內容斷言；原卷版面若與預期不同會直接失敗，不做靜默
猜測。執行：

    python -X utf8 scripts/parse/repair_115_other_manual.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402

from scripts.parse import patterns as P  # noqa: E402
from scripts.parse.answer_extractor import parse_answer_pdf  # noqa: E402

DATA_ROOT = ROOT / "考古題庫"

IMMIGRATION = "國境警察學系移民組"
CORRECTIONS = "犯罪防治學系矯治組"


class RepairError(RuntimeError):
    pass


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def pdf_text(pdf_path: Path) -> str:
    with pymupdf.open(str(pdf_path)) as document:
        text = "\n".join(page.get_text() for page in document)
    return P.replace_pua_chars(text).replace("\r\n", "\n")


def content_lines(region: str) -> list[str]:
    """依專案標頭/注意事項規則過濾，回傳題目內容行。"""
    lines: list[str] = []
    for raw in region.splitlines():
        line = raw.strip()
        if not line:
            continue
        if P.is_header_line(line) or P.is_note_line(line):
            continue
        lines.append(line)
    return lines


def official_answers(answer_path: Path) -> dict[int, str]:
    answers = parse_answer_pdf(answer_path)
    normalized: dict[int, str] = {}
    for number, value in answers.items():
        text = re.sub(r"\s+", "", str(value).upper())
        if text in ("A", "B", "C", "D") or text == "送分":
            normalized[int(number)] = text
        else:
            letters = [c for c in "ABCD" if c in text]
            normalized[int(number)] = "或".join(letters)
    return normalized


def find_phantom(questions: list[dict[str, Any]], number: int, stem_start: str) -> dict[str, Any]:
    hits = [
        q
        for q in questions
        if q.get("type") == "choice"
        and q.get("number") == number
        and str(q.get("stem") or "").startswith(stem_start)
    ]
    if len(hits) != 1:
        raise RepairError(f"找不到唯一幽靈題：number={number} stem 起頭 {stem_start!r}（{len(hits)} 筆）")
    return hits[0]


# ------------------------------------------------------------------
# 1) 監獄官 國文：重建 10 題選擇題
# ------------------------------------------------------------------
def fix_corrections_guowen() -> str:
    subject_dir = DATA_ROOT / CORRECTIONS / "115年" / "國文(作文與測驗)"
    json_path = subject_dir / "試題.json"
    payload = read_json(json_path)

    text = pdf_text(subject_dir / "試題.pdf")
    marker = "乙、測驗部分"
    idx = text.find(marker)
    if idx < 0:
        raise RepairError("監獄官國文：找不到「乙、測驗部分」")
    lines = content_lines(text[idx + len(marker):])

    questions: list[dict[str, Any]] = []
    stem_lines: list[str] = []
    options: dict[str, str] = {}
    current: str | None = None

    def flush() -> None:
        nonlocal stem_lines, options, current
        if set(options) != {"A", "B", "C", "D"}:
            raise RepairError(
                f"監獄官國文第 {len(questions) + 1} 題選項不完整：{sorted(options)}"
            )
        stem = "\n".join(stem_lines).strip()
        if not stem:
            raise RepairError(f"監獄官國文第 {len(questions) + 1} 題題幹空白")
        questions.append(
            {
                "number": len(questions) + 1,
                "type": "choice",
                "stem": stem,
                "section": None,
                "options": dict(options),
            }
        )
        stem_lines, options, current = [], {}, None

    option_re = re.compile(r"^\(([A-D])\)\s*(.*)$")
    for line in lines:
        match = option_re.match(line)
        if match:
            label, rest = match.group(1), match.group(2)
            if label in options:
                raise RepairError(f"監獄官國文：選項 {label} 重複出現")
            expected = "ABCD"[len(options)]
            if label != expected:
                raise RepairError(
                    f"監獄官國文：選項順序異常（預期 {expected}，實際 {label}）"
                )
            options[label] = rest
            current = label
            if label == "D":
                flush()
            continue
        if current is not None:
            # 選項跨行：併回目前選項
            options[current] = (options[current] + " " + line).strip()
        else:
            stem_lines.append(line)

    if len(questions) != 10:
        raise RepairError(f"監獄官國文：重建題數 {len(questions)} != 10")

    answers = official_answers(subject_dir / "答案.pdf")
    for question in questions:
        number = question["number"]
        if number not in answers:
            raise RepairError(f"監獄官國文：官方答案缺第 {number} 題")
        question["answer"] = answers[number]

    existing = payload["questions"]
    if any(q.get("type") == "choice" for q in existing):
        return "犯罪防治學系矯治組/115年/國文(作文與測驗)：已修復（略過）"
    if [q.get("number") for q in existing] != ["一", "二"]:
        raise RepairError("監獄官國文：申論題結構異常")

    payload["questions"] = existing + questions
    payload["_answer_source"] = "答案.pdf"
    payload["_answers_merged"] = len(questions)
    write_json(json_path, payload)
    return "犯罪防治學系矯治組/115年/國文(作文與測驗)：重建 10 題選擇題"


# ------------------------------------------------------------------
# 2) 移民 行政法：移除幽靈 #9、重建申論題一/二
# ------------------------------------------------------------------
def fix_immigration_admin_law() -> str:
    subject_dir = DATA_ROOT / IMMIGRATION / "115年" / "行政法"
    json_path = subject_dir / "試題.json"
    payload = read_json(json_path)

    if any(
        q.get("type") == "essay"
        for q in payload["questions"]
    ) and not any(
        q.get("type") == "choice"
        and q.get("number") == 9
        and str(q.get("stem") or "").startswith("條規定")
        for q in payload["questions"]
    ):
        return "國境警察學系移民組/115年/行政法：已修復（略過）"

    phantom = find_phantom(payload["questions"], 9, "條規定")
    payload["questions"].remove(phantom)

    # 被誤收進 notes 的申論題一前半，放回題幹（notes 只保留真正的注意事項）。
    notes = payload.get("notes") or []
    leak_start = next(
        (i for i, line in enumerate(notes) if line.startswith("為執行國家培養警察人員")),
        None,
    )
    if leak_start is None:
        raise RepairError("移民行政法：notes 找不到被吞的申論題內容")
    del notes[leak_start:]

    text = pdf_text(subject_dir / "試題.pdf")
    start = text.find("為執行國家培養警察人員")
    end = text.find("乙、測驗題部分")
    cut = text.find("乙依甲機關")
    if not (0 < start < cut < end):
        raise RepairError("移民行政法：申論題區段定位失敗")

    essay_one = "\n".join(content_lines(text[start:cut])).strip()
    essay_two = "\n".join(content_lines(text[cut:end])).strip()
    for label, stem in (("一", essay_one), ("二", essay_two)):
        if "25 分" not in stem or "行政法院" not in stem:
            raise RepairError(f"移民行政法：申論題{label}內容異常")

    essays = [
        {"number": "一", "type": "essay", "stem": essay_one, "section": None},
        {"number": "二", "type": "essay", "stem": essay_two, "section": None},
    ]
    choices = [q for q in payload["questions"] if q.get("type") == "choice"]
    numbers = sorted(q["number"] for q in choices)
    if numbers != list(range(1, 26)):
        raise RepairError(f"移民行政法：選擇題號異常 {numbers}")
    payload["questions"] = essays + choices
    write_json(json_path, payload)
    return "國境警察學系移民組/115年/行政法：重建申論題 2 題、移除幽靈選擇題 9"


# ------------------------------------------------------------------
# 3) 入出國及移民法規：Q6 取回選項、補回真實第 15 題
# ------------------------------------------------------------------
def fix_immigration_regulations() -> str:
    subject_dir = (
        DATA_ROOT
        / IMMIGRATION
        / "115年"
        / "入出國及移民法規(包括入出國及移民法、人口販運防制法、國籍法、臺灣地區與大陸地區人民關係條例、香港澳門關係條例)"
    )
    json_path = subject_dir / "試題.json"
    payload = read_json(json_path)
    questions = payload["questions"]

    if not any(
        q.get("type") == "choice"
        and q.get("number") == 15
        and str(q.get("stem") or "").startswith("條規定")
        for q in questions
    ):
        return "國境警察學系移民組/115年/入出國及移民法規：已修復（略過）"

    q6 = next(q for q in questions if q.get("type") == "choice" and q.get("number") == 6)
    phantom = find_phantom(questions, 15, "條規定")
    if not str(q6.get("stem") or "").endswith("第"):
        raise RepairError("入出國及移民法規：第 6 題題幹結尾異常")

    expected_options = {
        "A": "社區式安置服務處所",
        "B": "庇護式安置服務處所",
        "C": "工作式安置服務處所",
        "D": "開放式安置服務處所",
    }
    if phantom.get("options") != expected_options:
        raise RepairError("入出國及移民法規：幽靈 15 選項不是第 6 題的選項")

    q6["stem"] = q6["stem"].rstrip() + "15 " + phantom["stem"]
    q6["options"] = phantom["options"]

    # 以原卷文字重建真正的第 15 題。考卷題號是獨立一行的「15」；
    # 第 6 題題幹內的「15 條規定…」後面接有文字，不會誤中。
    text = pdf_text(subject_dir / "試題.pdf")
    matches = list(re.finditer(r"(?m)^15[ \t]*$", text))
    if len(matches) != 1:
        raise RepairError("入出國及移民法規：PDF 第 15 題定位失敗")
    start = matches[0].end()
    m16 = re.search(r"(?m)^16[ \t]*$", text[start:])
    if not m16:
        raise RepairError("入出國及移民法規：PDF 第 16 題定位失敗")
    block_lines = content_lines(text[start:start + m16.start()])
    option_index = next(
        (i for i, line in enumerate(block_lines) if line.startswith("(A)")),
        None,
    )
    if option_index is None:
        raise RepairError("入出國及移民法規：第 15 題缺選項")
    stem15 = "\n".join(block_lines[:option_index]).strip()
    opts: dict[str, str] = {}
    current: str | None = None
    for line in block_lines[option_index:]:
        om = re.match(r"^\(([A-D])\)\s*(.*)$", line)
        if om:
            opts[om.group(1)] = om.group(2)
            current = om.group(1)
        elif current:
            opts[current] += " " + line
    if set(opts) != {"A", "B", "C", "D"}:
        raise RepairError(f"入出國及移民法規：第 15 題選項不完整 {sorted(opts)}")

    answers = official_answers(subject_dir / "答案.pdf")
    if answers.get(6) != "A":
        raise RepairError(f"入出國及移民法規：官方第 6 題答案異常 {answers.get(6)!r}")
    q6["answer"] = answers[6]

    real15 = {
        "number": 15,
        "type": "choice",
        "stem": stem15,
        "section": phantom.get("section"),
        "options": opts,
        "answer": answers.get(15),
    }
    if not real15["answer"]:
        raise RepairError("入出國及移民法規：官方第 15 題答案缺漏")

    questions[questions.index(phantom)] = real15
    write_json(json_path, payload)
    return "國境警察學系移民組/115年/入出國及移民法規：修復第 6 題選項並補回第 15 題"


# ------------------------------------------------------------------
# 4) 幽靈題併回申論題（資料庫應用 #99、刑法 #3、移民英文 #250）
# ------------------------------------------------------------------
def merge_phantom_into_essay(
    subject_dir: Path,
    phantom_number: int,
    phantom_start: str,
    essay_number: str,
    join_text: str,
    expect_tail: str,
) -> None:
    json_path = subject_dir / "試題.json"
    payload = read_json(json_path)
    if not any(
        q.get("type") == "choice"
        and q.get("number") == phantom_number
        and str(q.get("stem") or "").startswith(phantom_start)
        for q in payload["questions"]
    ):
        return
    phantom = find_phantom(payload["questions"], phantom_number, phantom_start)
    essay = next(
        (q for q in payload["questions"] if q.get("number") == essay_number),
        None,
    )
    if essay is None or essay.get("type") != "essay":
        raise RepairError(f"{subject_dir.name}：申論題 {essay_number} 不存在")
    if phantom.get("options"):
        raise RepairError(f"{subject_dir.name}：幽靈題帶有選項，拒絕合併")
    essay["stem"] = essay["stem"].rstrip() + join_text + phantom["stem"]
    if expect_tail not in essay["stem"][-30:]:
        raise RepairError(f"{subject_dir.name}：合併後題幹結尾異常")
    payload["questions"].remove(phantom)
    write_json(json_path, payload)


# ------------------------------------------------------------------
# 5) 監獄官 國文已在 fix_corrections_guowen 處理；其餘合併修正
# ------------------------------------------------------------------
def run() -> list[str]:
    reports = [
        fix_corrections_guowen(),
        fix_immigration_admin_law(),
        fix_immigration_regulations(),
    ]

    merge_phantom_into_essay(
        DATA_ROOT / IMMIGRATION / "115年" / "資料庫應用",
        phantom_number=99,
        phantom_start="號。而他的農地地號",
        essay_number="一",
        join_text="\n99 ",
        expect_tail="作物編號。",
    )
    reports.append("國境警察學系移民組/115年/資料庫應用：幽靈題 99 併回申論題一")

    merge_phantom_into_essay(
        DATA_ROOT / CORRECTIONS / "115年" / "刑法與少年事件處理法",
        phantom_number=3,
        phantom_start="人裁定移送",
        essay_number="四",
        join_text="\n3 ",
        expect_tail="25 分",
    )
    reports.append("犯罪防治學系矯治組/115年/刑法與少年事件處理法：幽靈題 3 併回申論題四")

    merge_phantom_into_essay(
        DATA_ROOT / IMMIGRATION / "115年" / "外國文(英文兼試移民專業英文)",
        phantom_number=250,
        phantom_start="words.",
        essay_number="二",
        join_text="\n250 ",
        expect_tail="concrete examples.",
    )
    reports.append("國境警察學系移民組/115年/外國文(英文兼試移民專業英文)：幽靈題 250 併回申論題二")

    return reports


def main() -> int:
    parser = argparse.ArgumentParser(description="修復 115 年新增考卷的人工解析問題")
    parser.parse_args()
    try:
        for report in run():
            print(report)
    except Exception as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
