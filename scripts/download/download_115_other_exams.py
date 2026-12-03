#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下載考選部 115 年國安情報、移民行政與司法監獄官三等考試的官方試題與答案。

115 年起警察特考與國家安全情報人員、移民行政人員合辦（考試代碼 115060，
與警察人員同一官方頁面）；司法人員特考監獄官三等屬代碼 115120，
官方分列「監獄官(男)」與「監獄官(女)」兩個類科代碼但使用同一套試卷。

本腳本沿用 download_115_police.py 的安全控制（TLS 驗證、PDF 檔頭、
EOF 檢查、PyMuPDF 可開啟驗證、SHA-256 記錄），並以「資料庫資料夾／科目」
去重：同一科目在多個官方類科代碼下重複出現時，驗證各連結位元組一致後
僅保留一份檔案。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.download.download_115_police import (  # noqa: E402
    BASE_URL,
    FILE_NAMES,
    HEADERS,
    make_session,
    normalize_subject,
    query_values,
    sha256_bytes,
    subject_from_link,
    validate_pdf_bytes,
)
from bs4 import BeautifulSoup, Tag  # noqa: E402


YEAR = 115
GREGORIAN_YEAR = 2026

# 官方類科代碼 → 既有資料庫資料夾（對應考選部頁面 chk_<exam>_<code> 標籤）。
EXAMS: "OrderedDict[str, dict[str, Any]]" = OrderedDict(
    [
        (
            "115060",
            {
                "exam_name": "公務人員特種考試警察人員、一般警察人員、"
                             "國家安全情報人員、移民行政人員考試",
                "page": (
                    "https://wwwq.moex.gov.tw/exam/"
                    "wFrmExamQandASearch.aspx?e=115060&y=2026"
                ),
                "categories": OrderedDict(
                    [
                        ("502", {"folder": "公共安全學系情報組",
                                 "official": "國家安全情報人員考試三等考試_情報組(選試英文)",
                                 "subjects": 6}),
                        ("701", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試英文)",
                                 "subjects": 6}),
                        ("702", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試西班牙文)",
                                 "subjects": 6}),
                        ("703", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試韓文)",
                                 "subjects": 6}),
                        ("704", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試越南文)",
                                 "subjects": 6}),
                        ("705", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試泰文)",
                                 "subjects": 6}),
                        ("706", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科一般組(選試印尼文)",
                                 "subjects": 6}),
                        ("707", {"folder": "國境警察學系移民組",
                                 "official": "移民行政人員考試三等考試_移民行政類科資訊組",
                                 "subjects": 6}),
                    ]
                ),
            },
        ),
        (
            "115120",
            {
                "exam_name": "公務人員特種考試司法人員考試",
                "page": (
                    "https://wwwq.moex.gov.tw/exam/"
                    "wFrmExamQandASearch.aspx?e=115120&y=2026"
                ),
                "categories": OrderedDict(
                    [
                        ("116", {"folder": "犯罪防治學系矯治組",
                                 "official": "司法三等三等考試_監獄官(男)類科",
                                 "subjects": 8}),
                        ("117", {"folder": "犯罪防治學系矯治組",
                                 "official": "司法三等三等考試_監獄官(女)類科",
                                 "subjects": 8}),
                    ]
                ),
            },
        ),
    ]
)

MANIFEST_NAME = "115_import_manifest_other.json"

# 去重後每個資料庫資料夾應有的科目數（與官方頁面逐一核對）。
EXPECTED_UNIQUE_SUBJECTS = {
    "公共安全學系情報組": 6,
    "國境警察學系移民組": 11,
    "犯罪防治學系矯治組": 8,
}

IMMIGRATION_INFO_SUBJECTS = {
    "資料庫應用",
    "資訊管理與應用",
    "資通訊及網路安全",
}


def utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def folder_subject(official: str) -> str:
    """科目資料夾名：比照 114 年慣例把全形括號正規化為半形。"""
    name = normalize_subject(official)
    name = name.replace("（", "(").replace("）", ")")
    return name


def fetch_html(session, url: str, marker: str) -> str:
    response = session.get(url, timeout=60, verify=True)
    response.raise_for_status()
    if response.apparent_encoding:
        response.encoding = response.apparent_encoding
    text = response.text
    if marker not in text:
        raise RuntimeError(f"考選部頁面內容不符預期，未找到：{marker}")
    return text


def scrape_entries(
    page_html: str, exam_code: str, categories: "OrderedDict[str, dict[str, str | int]]"
) -> list[dict[str, Any]]:
    """解析單一考試頁面，回傳每個（類科, 科目, 檔案類型）的唯一連結。"""
    soup = BeautifulSoup(page_html, "lxml")
    collected: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    for link in soup.find_all("a", href=True):
        if not isinstance(link, Tag):
            continue
        href = str(link.get("href", ""))
        if "wHandExamQandA_File.ashx" not in href:
            continue
        params = query_values(href)
        code = params.get("code") or params.get("e")
        category_code = params.get("c")
        file_type = params.get("t")
        if code != exam_code or category_code not in categories:
            continue
        if file_type not in FILE_NAMES:
            continue

        official_subject = subject_from_link(link)
        subject = folder_subject(official_subject)
        if (
            categories[category_code]["folder"] == "國境警察學系移民組"
            and subject in IMMIGRATION_INFO_SUBJECTS
        ):
            continue
        absolute_url = urljoin(BASE_URL, href)
        key = (category_code, subject, file_type, absolute_url)
        collected[key] = {
            "exam_code": exam_code,
            "category_code": category_code,
            "category_folder": categories[category_code]["folder"],
            "official_category": categories[category_code]["official"],
            "subject": subject,
            "official_subject": official_subject,
            "file_type": file_type,
            "file_name": FILE_NAMES[file_type],
            "url": absolute_url,
        }

    entries = sorted(
        collected.values(),
        key=lambda item: (
            list(categories).index(str(item["category_code"])),
            str(item["subject"]),
            str(item["file_type"]),
        ),
    )
    if not entries:
        raise RuntimeError(f"考試 {exam_code} 沒有從官方頁面解析出任何下載連結")
    return entries


def validate_catalog(all_entries: list[dict[str, Any]]) -> dict[str, Any]:
    subjects_by_category: dict[tuple[str, str], set[str]] = defaultdict(set)
    types_by_subject: dict[tuple[str, str], set[str]] = defaultdict(set)

    for item in all_entries:
        key = (str(item["exam_code"]), str(item["category_code"]))
        subjects_by_category[key].add(str(item["subject"]))
        types_by_subject[(str(item["category_folder"]), str(item["subject"]))].add(
            str(item["file_type"])
        )

    errors: list[str] = []
    for exam_code, exam in EXAMS.items():
        for code, info in exam["categories"].items():
            actual = len(subjects_by_category.get((exam_code, code), set()))
            expected = int(info["subjects"])
            if actual != expected:
                errors.append(
                    f"{exam_code} 類科 {code} {info['official']}："
                    f"預期 {expected} 科，實際 {actual} 科"
                )

    subjects_by_folder: dict[str, set[str]] = defaultdict(set)
    for item in all_entries:
        subjects_by_folder[str(item["category_folder"])].add(str(item["subject"]))
    for folder, expected in EXPECTED_UNIQUE_SUBJECTS.items():
        actual = len(subjects_by_folder.get(folder, set()))
        if actual != expected:
            errors.append(
                f"{folder}：預期去重後 {expected} 科，實際 {actual} 科"
            )

    no_question = [
        f"{folder}/{subject}"
        for (folder, subject), types in types_by_subject.items()
        if "Q" not in types
    ]
    if no_question:
        errors.append(f"{len(no_question)} 科缺試題連結：{no_question[:5]}")

    if errors:
        raise RuntimeError("官方目錄驗證失敗：\n- " + "\n- ".join(errors))

    corrected = sum(1 for item in all_entries if item["file_type"] == "M")
    return {
        "exam_codes": list(EXAMS),
        "category_count": sum(len(e["categories"]) for e in EXAMS.values()),
        "unique_subjects_by_folder": {
            folder: sorted(subjects_by_folder[folder])
            for folder in EXPECTED_UNIQUE_SUBJECTS
        },
        "unique_subject_copies": sum(
            len(v) for v in subjects_by_folder.values()
        ),
        "download_links": len(all_entries),
        "corrected_answers": corrected,
    }


def download_pdf_bytes(session, url: str) -> bytes:
    """下載並驗證單一 PDF；連線中斷等暫時性錯誤重試。"""
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            response = session.get(url, timeout=120, verify=True)
            response.raise_for_status()
            data = response.content
            content_type = response.headers.get("Content-Type", "")
            validate_pdf_bytes(data, url, content_type)
            return data
        except Exception as exc:  # noqa: BLE001 - 逐檔重試後再上拋
            last_error = exc
            if attempt < 4:
                time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"下載失敗：{url}：{last_error}")


def run(output: Path, overwrite: bool, pause: float) -> dict[str, Any]:
    session = make_session()

    all_entries: list[dict[str, Any]] = []
    for exam_code, exam in EXAMS.items():
        page_html = fetch_html(session, exam["page"], exam_code)
        all_entries.extend(
            scrape_entries(page_html, exam_code, exam["categories"])
        )
    catalog = validate_catalog(all_entries)

    # 以 (資料夾, 科目, 檔案類型) 去重：同科多類科的連結必須位元組一致。
    groups: "OrderedDict[tuple[str, str, str], list[dict[str, Any]]]" = OrderedDict()
    for item in all_entries:
        key = (
            str(item["category_folder"]),
            str(item["subject"]),
            str(item["file_type"]),
        )
        groups.setdefault(key, []).append(item)

    files: list[dict[str, Any]] = []
    downloaded = 0
    cached = 0

    for index, (key, members) in enumerate(groups.items(), start=1):
        folder, subject, file_type = key
        first = members[0]
        destination = (
            output / folder / f"{YEAR}年" / subject / str(first["file_name"])
        )

        if destination.exists() and not overwrite:
            data = destination.read_bytes()
            validate_pdf_bytes(data, str(destination))
            was_cached = True
        else:
            # 首個連結下載後，其餘類科連結逐一比對位元組，確保同一份考卷。
            data = download_pdf_bytes(session, str(first["url"]))
            if pause:
                time.sleep(pause)
            shas = [sha256_bytes(data)]
            for member in members[1:]:
                other = download_pdf_bytes(session, str(member["url"]))
                shas.append(sha256_bytes(other))
                if pause:
                    time.sleep(pause)
            if len(set(shas)) != 1:
                raise RuntimeError(
                    f"同科目多類科檔案位元組不一致：{folder}/{subject}/{file_type}，"
                    f"sha256={shas}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            temp = destination.with_suffix(destination.suffix + ".part")
            temp.write_bytes(data)
            temp.replace(destination)
            was_cached = False

        downloaded += int(not was_cached)
        cached += int(was_cached)

        files.append(
            {
                **first,
                "member_category_codes": [str(m["category_code"]) for m in members],
                "member_exam_codes": sorted({str(m["exam_code"]) for m in members}),
                "urls": [str(m["url"]) for m in members],
                "relative_path": destination.as_posix(),
                "bytes": len(data),
                "sha256": sha256_bytes(data),
                "cached": was_cached,
            }
        )
        status = "快取" if was_cached else "下載"
        print(
            f"[{index:03d}/{len(groups):03d}] {status} "
            f"{folder}/{YEAR}年/{subject}/{first['file_name']} "
            f"({len(data) / 1024:.0f} KiB, {len(members)} 類科)"
        )

    manifest = {
        "schema_version": 1,
        "generated_at": utc_now(),
        "year": YEAR,
        "gregorian_year": GREGORIAN_YEAR,
        "exams": {
            code: {"exam_name": exam["exam_name"], "official_page": exam["page"]}
            for code, exam in EXAMS.items()
        },
        "catalog": catalog,
        "downloaded": downloaded,
        "cached": cached,
        "files": files,
    }
    manifest_path = output / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"\n完成：{catalog['category_count']} 官方類科、"
        f"{catalog['unique_subject_copies']} 去重科次、{len(files)} 個官方檔案"
    )
    print(f"清單：{manifest_path}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(
        description="下載考選部 115 年國安情報／移民行政／司法監獄官三等試題與答案"
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("考古題庫"),
        help="資料庫根目錄（預設：考古題庫）",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="即使本地已有有效 PDF 仍重新下載",
    )
    parser.add_argument(
        "--pause",
        type=float,
        default=0.3,
        help="每次新下載後暫停秒數（預設 0.3）",
    )
    args = parser.parse_args()

    try:
        run(args.output, args.overwrite, max(0.0, args.pause))
    except Exception as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
