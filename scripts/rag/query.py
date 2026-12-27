#!/usr/bin/env python3
"""Query local exam questions with original citations; no paid API or generator."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qs, quote, urlsplit

if __package__:
    from .retrieval import (LEGACY_EMBEDDING_TEXT_VERSION, LEGACY_INDEX_WARNING, Retriever, add_search_arguments,
                            embedding_text_version, search_arguments, parse_search_args, load_reranker)
    from .answer import generate_answer
else:
    from retrieval import (LEGACY_EMBEDDING_TEXT_VERSION, LEGACY_INDEX_WARNING, Retriever, add_search_arguments,
                           embedding_text_version, search_arguments, parse_search_args, load_reranker)
    from answer import generate_answer

MOEX_CORRECTION_INFO_URL = "https://wwwq.moex.gov.tw/exam/wFrmExamQandASearch.aspx"
LOW_CONFIDENCE_NOTICE = "找不到高度相關的考題，以下結果僅供參考"


def _is_official_exam_pdf(url, *, file_type=None):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    return (parsed.scheme == "https" and parsed.netloc == "wwwq.moex.gov.tw"
            and parsed.path == "/exam/wHandExamQandA_File.ashx"
            and (file_type is None or parse_qs(parsed.query, keep_blank_values=True).get("t") == [file_type]))


def _one_line(value):
    return " ".join(str(value).split())


def is_official_law_url(url):
    if not isinstance(url, str) or not url.startswith("https://law.moj.gov.tw/"):
        return False
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    return (parsed.scheme == "https" and parsed.netloc == "law.moj.gov.tw"
            and parsed.path.startswith("/LawClass/") and bool(parsed.query))


def format_law_modified_date(value):
    if not isinstance(value, str) or len(value) != 8 or not value.isdecimal():
        return "日期未提供"
    year, month, day = int(value[:4]) - 1911, int(value[4:6]), int(value[6:])
    if year <= 0 or not 1 <= month <= 12 or not 1 <= day <= 31:
        return "日期未提供"
    return f"民國{year}年{month}月{day}日"


def truncate_law_content(content, limit=300):
    content = str(content or "")
    if len(content) <= limit:
        return content
    return content[:limit].rstrip() + "…（內容已截斷）"


def is_legal_subject(subject):
    return isinstance(subject, str) and any(term in subject for term in ("法", "警察", "勤務", "偵查", "消防", "交通", "移民", "國境", "實務"))


def _result_years(item):
    occurrences = item.get("citations") or item.get("appears_in", [])
    years = {str(row["year"]) for row in occurrences
             if isinstance(row, dict) and row.get("year") is not None}
    return sorted(years, key=lambda year: (0, int(year)) if year.isdecimal() else (1, year))


def group_citations(citations):
    groups = {}
    for index, citation in enumerate(citations):
        # Unknown URLs are not evidence of a shared PDF.
        url = citation.get("question_pdf_url")
        if isinstance(url, str) and url:
            key = ("url", url)
        else:
            key = ("source", citation.get("path"), citation.get("number"))
            try:
                hash(key)
            except TypeError:
                key = ("unresolved", index)
        groups.setdefault(key, []).append(citation)
    return list(groups.values())


def format_laws(laws):
    if not laws:
        return ""
    lines = ["相關現行條文"]
    for law in laws:
        lines.extend([
            "",
            f"{_one_line(law.get('law_name'))} {_one_line(law.get('article_no'))}"
            f"（法規最後修正：{format_law_modified_date(law.get('law_modified_date'))}）",
            "條文內容：" + truncate_law_content(law.get("content", "")),
        ])
        if law.get("status_note"):
            lines.append("效力：" + _one_line(law["status_note"]))
        if is_official_law_url(law.get("url")):
            lines.append(f"[全國法規資料庫]({quote(law['url'], safe=':/?&=%#-._~+;,')})")
    return "\n".join(lines)


def format_references(refs):
    if not refs:
        return ""
    lines = ["參考資料（小飛象免費題庫）"]
    for index, reference in enumerate(refs, 1):
        lines.extend(["", f"[參{index}]", "第三方備考資料，非官方來源"])
        details = [f"科目：{_one_line(reference.get('subject')) or '未提供'}"]
        topic = _one_line(reference.get("topic"))
        year = reference.get("year")
        if topic:
            details.append("主題：" + topic)
        if year is not None:
            details.append(f"年度：{_one_line(year)}年")
        lines.append("；".join(details))
        url = reference.get("source_url")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            official_source = (parsed is not None and parsed.scheme == "https"
                               and parsed.hostname == "graceful-concha-f27741.netlify.app"
                               and not parsed.username and not parsed.password
                               and parsed.port in (None, 443))
        except ValueError:
            official_source = False
        if official_source:
            lines.append(f"[開啟原始資料]({quote(url, safe=':/?&=%#-._~+;,')})")
    return "\n".join(lines)


def format_results(results, *, include_notice=True, laws=None, refs=None):
    lines = []
    if include_notice and any(item.get("low_confidence") for item in results):
        lines.extend([LOW_CONFIDENCE_NOTICE, ""])
    for item in results:
        lines.append(f"{_one_line(item['rank'])}. {_one_line(item['question_id'])} [{_one_line(item.get('type'))}]")
        occurrences = item.get("citations") or item.get("appears_in", [])
        years = _result_years(item)
        if years:
            lines.append("年度：" + "、".join(f"民國{year}年" for year in years))
        legal_years = sorted({
            str(row["year"]) for row in occurrences
            if isinstance(row, dict) and row.get("year") is not None
            and is_legal_subject(row.get("subject"))
        }, key=lambda year: (0, int(year)) if year.isdecimal() else (1, year))
        articles = item.get("articles") or []
        if articles:
            appeared = [int(year) for year in _result_years(item) if year.isdecimal()]
            cutoff = f"{max(appeared) + 1911:04d}1231" if appeared else None
            changed = sorted({(article.get("law_name"), article.get("law_modified_date"))
                              for article in articles
                              if cutoff and isinstance(article.get("law_modified_date"), str)
                              and len(article["law_modified_date"]) == 8
                              and article["law_modified_date"].isdecimal()
                              and article["law_modified_date"] > cutoff})
            # shortcut: the law-level modified date can overstate article changes; exact alerts need article history.
            if changed:
                for law_name, modified in changed:
                    lines.append(f"出題後相關法規已修正（{_one_line(law_name)} {format_law_modified_date(modified)}），答案可能不同，請核對現行條文")
        else:
            for year in legal_years:
                lines.append(f"此為民國{year}年試題，法規可能已修正，請以現行條文為準")
        lines.append("題幹：" + " ".join(item.get("stem", "").split())[:120])
        if item.get("answer_conflicts"):
            lines.append("答案：待核實")
            reason = item.get(
                "answer_conflict_reason",
                "原始答案存在歧異，請核對官方答案及更正公告，詳見 --json 的 answer_conflicts",
            )
            lines.append("注意：" + _one_line(reason))
            lines.append("更正查詢：" + MOEX_CORRECTION_INFO_URL)
        elif item.get("answer_source") == "moex_official":
            label = "官方更正" if item.get("answer_correction") else "考選部官方"
            if item.get("answer_status") == "multiple":
                accepted = " 或 ".join(_one_line(value) for value in item.get("answer_values", []))
                lines.append(f"答案：{accepted} 均給分（{label}）")
            elif item.get("answer_status") == "free":
                lines.append(f"答案：一律給分（{label}）")
            elif item.get("answer") is not None:
                lines.append(f"答案：{_one_line(item['answer'])}（{label}）")
            answer_urls = item.get("answer_source_urls", [])
            preferred = next((url for url in answer_urls
                              if _is_official_exam_pdf(url, file_type="M")), None)
            preferred = preferred or next((url for url in answer_urls
                                           if _is_official_exam_pdf(url, file_type="S")), None)
            if preferred:
                lines.append("考選部答案 PDF：" + quote(preferred, safe=":/?&=%#-._~+;,"))
        elif item.get("answer") is not None:
            lines.append(f"答案：{_one_line(item['answer'])}")
        elif item.get("answer_status") == "free":
            lines.append("答案：送分")
        citations = group_citations(item.get("citations", []))
        visible = citations[:3]
        if item.get("answer_conflicts"):
            visible += [group for group in citations[3:]
                        if any(_is_official_exam_pdf(c.get("answer_pdf_url"), file_type="S") for c in group)]
        for group in visible:
            citation = group[0]
            categories = "、".join(sorted({_one_line(c.get('category')) for c in group}))
            label = "（來源資料夾題號，請核對官方試卷）" if item.get("answer_conflicts") else ""
            lines.append(f"出處：{categories}／{_one_line(citation.get('year'))}年／"
                         f"{_one_line(citation.get('subject'))}／第{_one_line(citation.get('number'))}題{label}")
            question_url = citation.get("question_pdf_url")
            question_display = ("未解析" if not isinstance(question_url, str) or not question_url else "非考選部試題"
                                if item.get("answer_conflicts") and not _is_official_exam_pdf(question_url, file_type="Q")
                                else quote(question_url, safe=":/?&=%#-._~+;,"))
            lines.append("試題 PDF：" + question_display)
            if item.get("answer_conflicts"):
                answer_urls = list(dict.fromkeys(c.get("answer_pdf_url") for c in group
                                                 if isinstance(c.get("answer_pdf_url"), str) and c.get("answer_pdf_url")))
                if any(c.get("answer_pdf_url") is not None and not isinstance(c.get("answer_pdf_url"), str) for c in group):
                    answer_urls.append(None)
                for url in answer_urls or [None]:
                    safe_url = ("未解析" if url is None else quote(url, safe=":/?&=%#-._~+;,")
                                if _is_official_exam_pdf(url, file_type="S") else "非考選部原始答案")
                    lines.append("原始答案 PDF：" + safe_url)
        if len(citations) > len(visible):
            lines.append(f"另有 {len(citations) - len(visible)} 筆出處（完整內容見 --json）")
        lines.append("")
    questions = "\n".join(lines).rstrip() if results else "查無符合題目。"
    law_text = format_laws(laws or [])
    reference_text = format_references(refs or [])
    return "\n\n".join(part for part in (questions, law_text, reference_text) if part)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("-k", type=int, default=5)
    parser.add_argument("--db", type=Path, default=Path("rag/index.sqlite"))
    parser.add_argument("--mode", choices=("hybrid", "keyword", "vector"), default="hybrid")
    parser.add_argument("--law-k", type=int, default=3, help="顯示相關現行條文數；0 關閉")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--answer", action="store_true",
                        help="使用檢索到的考題、現行條文與參考資料產生 AI 整理回答")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    add_search_arguments(parser)
    retriever = None
    try:
        args = parse_search_args(parser, argv)
        retriever = Retriever(args.db, device=args.device)
        if args.mode != "keyword" and embedding_text_version(retriever.meta) == LEGACY_EMBEDDING_TEXT_VERSION:
            print(LEGACY_INDEX_WARNING, file=sys.stderr)
        options = search_arguments(args)
        if getattr(args, "use_reranker", False):
            options["reranker"] = load_reranker(args.device)
        results = retriever.search(args.query, k=args.k, mode=args.mode, **options)
        if args.law_k < 0:
            raise ValueError("--law-k 不可小於 0")
        law_options = {key: options[key] for key in (
            "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations"
        )}
        law_options["min_vector_score"] = args.law_min_vector_score
        laws = retriever.search_laws(args.query, k=args.law_k, **law_options) if args.law_k else []
        refs = retriever.search_refs(args.query, k=3, **{
            key: options[key] for key in (
                "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations"
            )
        }) if hasattr(retriever, "search_refs") else []
        if args.answer:
            answer = (generate_answer(args.query, results, laws, refs=refs) if refs
                      else generate_answer(args.query, results, laws))
        else:
            answer = None
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"查詢失敗：{exc}\n")
    finally:
        if retriever is not None:
            retriever.close()
    if args.json:
        payload = {"results": results, "laws": laws, "refs": refs}
        if answer is not None:
            payload["answer"] = answer
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
        return
    answer_text = ""
    if answer is not None:
        answer_text = ("AI 整理回答（僅供參考，請以考選部公告與現行條文為準）\n"
                       + answer["text"] + "\n\n")
    print(answer_text + format_results(results, laws=laws, refs=refs))


if __name__ == "__main__":
    main()
