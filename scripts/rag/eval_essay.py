#!/usr/bin/env python3
"""Score generate_essay output against the fixed essay set rag/essay_eval_set.jsonl.

--essays DIR   read saved essays (<id>.json) and only score them; no model or network.
--generate     retrieve each question, call generate_essay, save essays to --out DIR, then score.

Both modes write a JSON report (--report, default rag/essay_eval_report.json) with the
run time, configured model name, ESSAY_SYSTEM_PROMPT sha256 and per-question + totalled scores.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

if __package__:
    from .answer import (ARTICLE_PATTERN, ESSAY_SYSTEM_PROMPT, TO_ASCII_DIGITS,
                         essay_enabled, generate_essay)
    from .retrieval import (Retriever, add_search_arguments, load_reranker,
                            parse_search_args, search_arguments)
else:
    from answer import (ARTICLE_PATTERN, ESSAY_SYSTEM_PROMPT, TO_ASCII_DIGITS,
                        essay_enabled, generate_essay)
    from retrieval import (Retriever, add_search_arguments, load_reranker,
                           parse_search_args, search_arguments)

ROOT = Path(__file__).resolve().parents[2]
ESSAY_LAW_K = 8  # 與 space/app.py 的 ESSAY_LAW_K 一致


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


LAW_NAMES = sorted(_load_json(ROOT / "rag" / "law_list.json"), key=len, reverse=True)
SIMPLIFIED_CHARS = {key for key in _load_json(ROOT / "rag" / "simplified_chars.json") if len(key) == 1}

_ARTICLE_SRC = r"第\s*\d+\s*條(?:\s*之\s*\d+)?"
_LAW_SUFFIX = r"(?:法|條例|通則|規則|規程|辦法|細則|標準|準則|綱要|要點|條文)"
_LAW_NAME_SRC = r"[^\s　，。；：、？！「」（）()《》〈〉【】]{2,30}?" + _LAW_SUFFIX
_MENTION_SRC = "|".join(re.escape(name) for name in LAW_NAMES)
# 「同法」「本法」也結尾於「法」：具名法規分支會把它們吃掉，故以 lookbehind 排除。
_EVENT = re.compile(
    rf"(?P<same>同法|本法)\s*(?P<art2>{_ARTICLE_SRC})"
    rf"|(?P<law>{_LAW_NAME_SRC})(?<![同本]法)\s*(?P<art1>{_ARTICLE_SRC})"
    + (rf"|(?P<mention>{_MENTION_SRC})" if _MENTION_SRC else "")
    + rf"|(?P<bare>{_ARTICLE_SRC})"
)


def _scan_text(text):
    """Normalize text for citation scanning: full-width digits, and the laws.jsonl
    「第131-1條」 numbering into the 之 form ARTICLE_PATTERN recognizes."""
    text = str(text).translate(TO_ASCII_DIGITS)
    return re.sub(r"第\s*(\d+)\s*[-—–－‐]\s*(\d+)\s*條", r"第\1條之\2", text)


def _article_key(text):
    match = ARTICLE_PATTERN.search(_scan_text(text))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)) if match.group(2) else None)


def _essay_text(essay):
    parts = [str(essay.get("title") or "")]
    sections = essay.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if isinstance(section, dict):
                parts += [str(section.get("heading") or ""), str(section.get("text") or "")]
    return "\n".join(part for part in parts if part)


def _must_cite(text, entries):
    """Count must_cite entries cited in the essay text. 「同法」／「本法」 and bare
    article numbers take the law most recently named; a bare number with no law
    named yet counts toward any target (same leniency as unverified_articles)."""
    targets = []
    for entry in entries or []:
        key = _article_key(entry.get("article")) if isinstance(entry, dict) else None
        if key:
            targets.append((str(entry.get("law") or ""), key))
    hits = set()
    current = None  # name of the law the latest citation refers to
    for found in _EVENT.finditer(_scan_text(text)):
        if found.group("law") is not None:
            raw = found.group("law")
            current = next((law for law, _ in targets if law and law in raw), re.sub(r"\s", "", raw))
            law, article = current, found.group("art1")
        elif found.group("same") is not None or found.group("bare") is not None:
            law = current
            article = found.group("art2") or found.group("bare")
        else:  # a corpus law name mentioned without an article updates the current law
            current = found.group("mention")
            continue
        key = _article_key(article)
        for index, (target_law, target_key) in enumerate(targets):
            if key == target_key and (law is None or law == target_law):
                hits.add(index)
    return hits, targets


def score_essay(essay, item, *, max_lines):
    """Score one generated essay dict against one eval-set item. Never raises on shape:
    a missing field simply makes that metric 0 or null."""
    essay = essay if isinstance(essay, dict) else {}
    text = _essay_text(essay)

    requirements = essay.get("requirements")
    present = isinstance(requirements, list)
    requirements = requirements if present else []
    section_ids = {section.get("id") for section in essay.get("sections") or []
                   if isinstance(section, dict) and isinstance(section.get("id"), str)}
    uncovered = []
    for order, entry in enumerate(requirements, 1):
        ids = entry.get("sectionIds") if isinstance(entry, dict) else None
        if not (isinstance(ids, list) and ids
                and all(isinstance(section_id, str) and section_id in section_ids for section_id in ids)):
            uncovered.append(str(entry.get("id") or f"r{order}") if isinstance(entry, dict) else f"r{order}")
    covered = None if not present else bool(requirements) and not uncovered
    match = None if not present else len(requirements) == item.get("sub_questions")

    hits, targets = _must_cite(text, item.get("must_cite"))

    compact = re.sub(r"\s+", "", text)
    key_points = [str(point) for point in item.get("key_points") or []]
    points_missed = [point for point in key_points if re.sub(r"\s+", "", point) not in compact]

    layout = essay.get("layout")
    overflow = None if not isinstance(layout, dict) else bool(
        layout.get("fits") is False or (layout.get("totalLines") or 0) > max_lines)

    return {
        "requirements_present": present,
        "requirements_total": len(requirements),
        "requirements_covered": covered,
        "requirements_uncovered": uncovered,
        "requirements_match_sub_questions": match,
        "sub_questions": item.get("sub_questions"),
        "must_cite_hit": len(hits),
        "must_cite_total": len(targets),
        "must_cite_missed": [f"{law}第{key[0]}條" + (f"之{key[1]}" if key[1] is not None else "")
                             for index, (law, key) in enumerate(targets) if index not in hits],
        "key_points_hit": len(key_points) - len(points_missed),
        "key_points_total": len(key_points),
        "key_points_missed": points_missed,
        "unverified_count": len(essay.get("unverified_articles") or []),
        "overflow": overflow,
        "simplified_chars": sum(1 for char in text if char in SIMPLIFIED_CHARS),
    }


def _load_set(path):
    items = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            if not isinstance(item, dict) or not item.get("id") or not item.get("question"):
                raise ValueError(f"測試集格式錯誤：{line[:80]}")
            items.append(item)
    return items


def _essay_from_file(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("essay"), dict):
        return data["essay"]
    if isinstance(data, dict) and isinstance(data.get("sections"), list):
        return data
    return None


def _score_dir(items, directory):
    scores, missing = {}, []
    for item in items:
        path = Path(directory) / f"{item['id']}.json"
        if not path.is_file():
            missing.append(item["id"])
            continue
        essay = _essay_from_file(path)
        if essay is None:
            missing.append(item["id"])
            continue
        scores[item["id"]] = essay
    if missing:
        raise ValueError(f"找不到或無法解讀擬答檔：{'、'.join(missing)}（{Path(directory)}/<id>.json）")
    return scores


def _generate(items, args, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    essays, errors = {}, {}
    retriever = Retriever(args.db, device=args.device)
    try:
        options = search_arguments(args)
        if getattr(args, "use_reranker", False):
            options["reranker"] = load_reranker(args.device)
        law_options = {key: options[key] for key in (
            "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations")}
        law_options["min_vector_score"] = args.law_min_vector_score
        for item in items:
            results = retriever.search(item["question"], k=args.k, mode=args.mode, **options)
            laws = retriever.search_laws(item["question"], k=args.law_k, **law_options) if args.law_k else []
            result = generate_essay(item["question"], results, laws)
            essay = result.get("essay") if isinstance(result, dict) else None
            if result.get("status") != "ok" or not isinstance(essay, dict):
                errors[item["id"]] = result.get("reason") or result.get("status") or "unknown"
                (out_dir / f"{item['id']}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"{item['id']} 產生失敗：{errors[item['id']]}", file=sys.stderr)
                continue
            essays[item["id"]] = essay
            (out_dir / f"{item['id']}.json").write_text(
                json.dumps(essay, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        retriever.close()
    return essays, errors


def _report(items, scores, errors, args):
    entries = []
    totals = {"questions": len(items), "scored": 0, "errors": 0,
              "must_cite_hit": 0, "must_cite_total": 0,
              "key_points_hit": 0, "key_points_total": 0,
              "unverified_count": 0, "simplified_chars": 0,
              "overflow": 0, "requirements_evaluated": 0, "requirements_covered": 0}
    for item in items:
        entry = {"id": item["id"], "kind": item.get("kind"), "subject": item.get("subject")}
        if item["id"] in errors:
            entry["error"] = errors[item["id"]]
            totals["errors"] += 1
        else:
            score = score_essay(scores[item["id"]], item, max_lines=args.max_lines)
            entry["score"] = score
            totals["scored"] += 1
            for key in ("must_cite_hit", "must_cite_total", "key_points_hit",
                        "key_points_total", "unverified_count", "simplified_chars"):
                totals[key] += score[key]
            totals["overflow"] += score["overflow"] is True
            totals["requirements_evaluated"] += score["requirements_present"]
            totals["requirements_covered"] += score["requirements_covered"] is True
        entries.append(entry)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": os.environ.get("RAG_LLM_MODEL") or None,
        "prompt_sha256": hashlib.sha256(ESSAY_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
        "mode": "generate" if args.generate else "score",
        "set": str(args.set),
        "max_lines": args.max_lines,
        "items": entries,
        "totals": totals,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", type=Path, default=Path("rag/essay_eval_set.jsonl"),
                        help="固定測試集（jsonl）")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--essays", type=Path, help="已存擬答目錄（<id>.json），只評分")
    modes.add_argument("--generate", action="store_true", help="檢索並呼叫 generate_essay 產生擬答")
    parser.add_argument("--out", type=Path, help="--generate 的擬答輸出目錄")
    parser.add_argument("--report", type=Path, default=Path("rag/essay_eval_report.json"))
    parser.add_argument("--max-lines", type=int, default=44, help="答題紙行數上限")
    parser.add_argument("--db", type=Path, default=Path("rag/index.sqlite"))
    parser.add_argument("--mode", choices=("hybrid", "keyword", "vector"), default="hybrid")
    parser.add_argument("-k", type=int, default=5)
    parser.add_argument("--law-k", type=int, default=ESSAY_LAW_K, help="申論檢索的條文數（同 space/app.py ESSAY_LAW_K）")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    add_search_arguments(parser)
    try:
        args = parse_search_args(parser, argv)
        items = _load_set(args.set)
        errors = {}
        if args.generate:
            if args.out is None:
                parser.error("--generate 需要 --out <擬答輸出目錄>")
            if not essay_enabled():
                missing = []
                if not any((os.environ.get(key) or "").strip()
                           for key in ("RAG_LLM_API_KEY", "RAG_LLM_FALLBACK_API_KEY")):
                    missing.append("RAG_LLM_API_KEY")
                url = (os.environ.get("RAG_ESSAY_MCP_URL") or "").strip()
                if not url.startswith(("http://", "https://")):
                    missing.append("RAG_ESSAY_MCP_URL")
                if not (os.environ.get("RAG_ESSAY_MCP_TOKEN") or "").strip():
                    missing.append("RAG_ESSAY_MCP_TOKEN")
                parser.exit(2, f"--generate 需要 API 金鑰與申論排版服務設定，缺少：{'、'.join(missing) or '設定無效'}。\n")
            scores, errors = _generate(items, args, args.out)
        else:
            scores = _score_dir(items, args.essays)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(2, f"評分失敗：{exc}\n")

    report = _report(items, scores, errors, args)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for entry in report["items"]:
        if "error" in entry:
            print(f"{entry['id']} error: {entry['error']}")
            continue
        score = entry["score"]
        print(f"{entry['id']} cite {score['must_cite_hit']}/{score['must_cite_total']} "
              f"points {score['key_points_hit']}/{score['key_points_total']} "
              f"req {score['requirements_total']}/{score['sub_questions']} covered={score['requirements_covered']} "
              f"unverified={score['unverified_count']} overflow={score['overflow']} "
              f"simplified={score['simplified_chars']}")
    print(f"報告：{args.report}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
