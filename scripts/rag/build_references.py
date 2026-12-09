#!/usr/bin/env python3
"""Build searchable third-party reference notes from the 小飛象 study materials."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote

from bs4 import BeautifulSoup


SITE_URL = "https://graceful-concha-f27741.netlify.app"
SOURCE_NAME = "小飛象免費題庫"
MAX_OUTPUT_BYTES = 40 * 1024 * 1024
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_YEAR = re.compile(r"\d+")


def _plain_text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def _without_label(value, label):
    return re.sub(rf"^\s*[【\[]?{label}[】\]]?\s*[:：]?\s*", "", value).strip()


def _reference_id(kind, subject, stable_key):
    value = f"{kind}\0{subject}\0{stable_key}".encode("utf-8")
    return hashlib.sha1(value).hexdigest()[:16]


def _group_name(group_dir):
    index = group_dir / "index.html"
    if not index.is_file():
        return group_dir.name
    soup = BeautifulSoup(index.read_text(encoding="utf-8-sig", errors="replace"), "html.parser")
    heading = soup.find("h1") or soup.find("title")
    return _plain_text(heading) or group_dir.name


def _essay_text(answer):
    lines = []
    for child in answer.children:
        name = getattr(child, "name", None)
        if name == "p" and "intro" in child.get("class", []):
            text = _plain_text(child.select_one(".rev-content") or child)
            text = _without_label(text, "前言")
            if text:
                lines.append("前言：" + text)
        elif name == "h4" and "sec-heading" in child.get("class", []):
            heading = _plain_text(child)
            if heading:
                lines.append(heading)
        elif name == "div" and "items-wrap" in child.get("class", []):
            for item in child.find_all(class_="item-block", recursive=False):
                title = _plain_text(item.select_one(".item-title"))
                if title:
                    lines.append(title)
                content = item.select_one(".item-content")
                if not content:
                    continue
                list_items = content.find_all("li")
                item_texts = [_plain_text(node) for node in list_items]
                if not item_texts:
                    item_texts = [_plain_text(node) for node in content.select(".item-text")]
                if not item_texts and not title:
                    item_texts = [_plain_text(content)]
                lines.extend(text for text in item_texts if text)
        elif name == "p" and "conclusion" in child.get("class", []):
            text = _plain_text(child.select_one(".rev-content") or child)
            text = _without_label(text, "小結")
            if text:
                lines.append("小結：" + text)
        elif name and "refs" in child.get("class", []):
            text = _without_label(_plain_text(child), "法條依據")
            if text:
                lines.append("依據：" + text)
    return "\n".join(lines).strip()


def _essay_records(site_dir, skipped):
    for path in sorted(site_dir.glob("g*/s*/*_申論題.html")):
        group_dir = path.parent.parent
        group = _group_name(group_dir)
        subject = path.name.removesuffix("_申論題.html")
        relative = path.relative_to(site_dir).as_posix()
        soup = BeautifulSoup(path.read_text(encoding="utf-8-sig", errors="replace"), "html.parser")
        for position, card in enumerate(soup.select("div.card"), 1):
            answer = card.select_one(".answer")
            text = _essay_text(answer) if answer else ""
            if not text:
                skipped[(subject, "essay_answer", "missing_answer")] += 1
                continue

            card_id = str(card.get("id") or f"card-{card.get('data-id') or position}")
            question = _plain_text(card.select_one(".question"))
            year_match = _YEAR.search(str(card.get("data-year") or ""))
            tags = [tag.strip() for tag in str(card.get("data-tags") or "").split("|") if tag.strip()]
            source_url = f"{SITE_URL}/{quote(relative, safe='/')}#{quote(card_id, safe='-._~')}"
            yield {
                "ref_id": _reference_id("essay_answer", subject, f"{relative}#{card_id}"),
                "kind": "essay_answer",
                "group": group,
                "subject": subject,
                "year": int(year_match.group()) if year_match else None,
                "cat": str(card.get("data-cat") or "").strip() or None,
                "topic": str(card.get("data-topic") or "").strip() or None,
                "question": question,
                "text": text,
                "laws": tags,
                "source_name": SOURCE_NAME,
                "source_url": source_url,
            }


def _slide_records(site_dir, skipped):
    try:
        import pymupdf
    except ImportError as exc:
        raise RuntimeError("解析簡報 PDF 需要 PyMuPDF，請先安裝 requirements.txt") from exc

    paths = sorted(site_dir.glob("g*/s*/*_備考簡報_簡易版.pdf"))
    for path in paths:
        group_dir = path.parent.parent
        group = _group_name(group_dir)
        subject = path.name.removesuffix("_備考簡報_簡易版.pdf")
        relative = path.relative_to(site_dir).as_posix()
        encoded_file = quote("/" + relative, safe="")
        with pymupdf.open(path) as document:
            for page_number, page in enumerate(document, 1):
                lines = [line.strip() for line in page.get_text().splitlines() if line.strip()]
                if any("真題" in line or "擬答" in line for line in lines[1:3]):
                    skipped[(subject, "slide", "essay_duplicate")] += 1
                    continue
                body = lines[1:]
                if body and re.fullmatch(r"\d{1,4}", body[-1]):
                    body = body[:-1]
                text = "\n".join(body).strip()
                if len(_CJK.findall(text)) < 40:
                    skipped[(subject, "slide", "short_or_empty")] += 1
                    continue

                topic = next((line for line in body if line), None)
                source_url = f"{SITE_URL}/viewer?file={encoded_file}#page={page_number}"
                yield {
                    "ref_id": _reference_id("slide", subject, f"{relative}#page-{page_number}"),
                    "kind": "slide",
                    "group": group,
                    "subject": subject,
                    "year": None,
                    "cat": None,
                    "topic": topic,
                    "text": text,
                    "laws": [],
                    "source_name": SOURCE_NAME,
                    "source_url": source_url,
                }


def build_references(site_dir):
    site_dir = Path(site_dir).resolve()
    if not site_dir.is_dir():
        raise ValueError(f"網站資料目錄不存在：{site_dir}")
    skipped = Counter()
    records = list(_essay_records(site_dir, skipped))
    records.extend(_slide_records(site_dir, skipped))
    return records, skipped


def _report_counts(records, skipped):
    counts = Counter((record["subject"], record["kind"]) for record in records)
    for (subject, kind), count in sorted(counts.items()):
        print(f"references\t{kind}\t{subject}\t{count}")
    for (subject, kind, reason), count in sorted(skipped.items()):
        print(f"skipped\t{kind}\t{subject}\t{reason}\t{count}")


def write_references(records, out):
    out = Path(out).resolve()
    payload = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for record in records
    )
    encoded = payload.encode("utf-8")
    if len(encoded) > MAX_OUTPUT_BYTES:
        raise ValueError(
            f"references.jsonl 超過 40 MiB（{len(encoded)} bytes）；不寫入輸出檔"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(encoded)
    return len(encoded)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-dir", type=Path, required=True, help="唯讀的小飛象下載資料目錄")
    parser.add_argument("--out", type=Path, default=Path("rag/references.jsonl"))
    args = parser.parse_args(argv)
    try:
        site_dir = args.site_dir.resolve()
        out = args.out.resolve()
        if out == site_dir or out.is_relative_to(site_dir):
            raise ValueError("輸出檔不可位於唯讀網站資料目錄內")
        records, skipped = build_references(site_dir)
        _report_counts(records, skipped)
        size = write_references(records, out)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"參考資料建置失敗：{exc}\n")
    print(json.dumps({
        "references": len(records),
        "skipped": sum(skipped.values()),
        "output": str(out),
        "output_bytes": size,
    }, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
