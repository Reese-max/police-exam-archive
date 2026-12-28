"""Search exam questions locally, or use a public HF Dataset in a Space."""

import argparse
import atexit
import base64
import hashlib
import hmac
import io
import json
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from html import escape
import os
from itertools import zip_longest
from pathlib import Path
import queue
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Lock, local
import time
import unicodedata
from urllib.parse import quote, urlsplit
from urllib.error import HTTPError
from urllib.request import Request as URLRequest, urlopen
import warnings
import zipfile

if os.environ.get("SPACES_ZERO_GPU"):
    import spaces

    @spaces.GPU(duration=1)
    def _zero_gpu_marker():
        """Register the required marker; actual retrieval runs on CPU."""
        pass


HERE = Path(__file__).resolve().parent
WEB = HERE / "web" / "dist"
ROOT = HERE if (HERE / "scripts/rag/retrieval.py").is_file() else HERE.parent
sys.path.insert(0, str(ROOT / "scripts/rag"))
from query import (LOW_CONFIDENCE_NOTICE, MOEX_CORRECTION_INFO_URL, _is_official_exam_pdf,
                   format_law_modified_date, format_results, group_citations, is_official_law_url,
                   truncate_law_content)
from retrieval import (ARTICLE_REFERENCE, LEGACY_EMBEDDING_TEXT_VERSION, LEGACY_INDEX_WARNING, Retriever,
                       add_search_arguments, cited_articles, embedding_text_version, last_named_law, law_aliases,
                       load_abbreviations, load_law_status, normalize_text, parse_search_args, search_arguments)
from answer import (MARKDOWN_LINK, _unlink, _valid_http_url, chat_enabled,
                    essay_enabled, essay_question as read_essay_question, generate_chat_answer,
                    generate_essay, grade_essay, plan_articles, plan_enabled, revise_essay, _essay_call, _essay_layout,
                    _essay_sheet, _essay_sheet_sections, _essay_limit_layout, _essay_line_limit,
                    _essay_question_points,
                    _chat_providers, _complete_text)


_index_thread = local()
executor = ThreadPoolExecutor(max_workers=1, initializer=lambda: setattr(_index_thread, "here", True))
# a new essay runs here so chat() can show its first draft while layout polishing continues;
# sized like the chat concurrency limit (30), it never touches SQLite
_essay_runner = ThreadPoolExecutor(max_workers=30)
# whole turns run here; not on _essay_runner, which chat() itself waits for
_chat_runner = ThreadPoolExecutor(max_workers=30)
_jobs, _JOBS_MAX = {}, 500  # apart from _answer_cache: a burst of other turns must not push out an essay
_JOB_ID = re.compile(r"[0-9a-f]{32}")
retriever = None
options = None
mode = None
ESSAY_LOCAL = None
law_k = 3
# an essay answers every sub-question from the articles: three hits miss whole sub-questions
# 16 raised the eval set's cited articles (11->13/17), but drafts grew ~6 lines and live ones (with
# judgments added) failed to trim to the sheet: 1 of 1 live, 1 of 4 local runs left no file
ESSAY_LAW_K = 8
law_min_score = None
_answer_cache = {}
_answer_requests = deque()
_article_plans = {}  # question -> (expiry, articles); [條n] in a later turn must still mean the same article
_report_lock = Lock()
_report_global_requests = deque()
_report_client_requests = {}
_report_rate_salt = secrets.token_bytes(16)
_REPORT_ID = re.compile(r"[0-9a-f]{16}\Z")
_REPORT_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+", re.IGNORECASE)
_REPORT_MOBILE = re.compile(r"(?<!\d)(?:\+?886[- ]?9\d{2}|09\d{2})[- ]?\d{3}[- ]?\d{3}(?!\d)")
_REPORT_LANDLINE = re.compile(r"(?<!\d)0[2-8](?:[- ]?\d){7,8}(?!\d)")
_REPORT_NATIONAL_ID = re.compile(r"(?<![A-Z0-9])[A-Z][12]\d{8}(?!\d)", re.IGNORECASE)
_OCR_DATA_URL = re.compile(r"^data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/]+={0,2})$")
_OCR_MAX_BYTES = 5 * 1024 * 1024
_OCR_SYSTEM_PROMPT = (
    "逐字轉寫圖片中的文字，保留換行；有考試題目時以題幹、選項、題號為主，"
    "沒有題目時照抄法條、課本或筆記等可讀文字；不要作答、不要解釋；"
    "完全看不到可讀文字才回『無法辨識題目』"
)
# "[題1]" anywhere, or a bare "題 3" only at the start; "選擇題 5 題", "題 107 年…" and
# "條 10 …" are new questions (a bare number stays one digit, so "題 12" needs brackets).
_SOURCE_REFERENCE = re.compile(r"[\[［【](?:題|條|參)\s*\d+[\]］】]|^\s*(?:題|條|參)\s*\d(?!\s*[\d年])")
# "申論：…" plus the ways people actually ask, e.g. "請幫我寫一篇申論題：…"; the colon keeps
# questions about essays ("申論題怎麼準備？") out of essay mode
_ESSAY_PREFIX = re.compile(
    r"^\s*(?:(?:可以|能不能|能否)?(?:請|麻煩)?(?:幫我|替我|你)?(?:寫|擬|作答|回答)?(?:一篇|一題|一份|這題)?)?"
    r"\s*申論(?:題)?(?:的?擬答)?\s*[：:]\s*(.+)", re.DOTALL)
_GRADE_INTENT = re.compile(
    r"^\s*(?:(?:請)?(?:批改|批閱)\s*[：:]|(?:請)?幫我"
    r"(?:批改(?:一下)?|批閱(?:一下)?|改(?:一下)?(?:這題|這道)?申論(?:題)?))")
_GRADE_START = re.compile(
    r"^\s*(?:請)?(?:幫我)?(?:批改(?:一下)?|批閱(?:一下)?|改(?:一下)?(?:這題|這道)?申論(?:題)?)\s*[：:]\s*",
    re.DOTALL)
# A bare 「答案：/作答：」 marks the answer only at a line start: the question itself can say
# 「分項作答：一、…」. The explicit 「我的答案／我的作答」 forms still work inline.
_GRADE_ANSWER = re.compile(r"(?m)(?:^\s*(?:答案|作答)|我的答案|我的作答)\s*[：:]\s*")
_GRADE_ANSWER_LINE = re.compile(r"(?m)^\s*(?:我的)?(?:答案|作答)\s*[：:]\s*")
# Enter sends the message on a phone, so the form that fits on one line comes first
_GRADE_FORMAT = "格式範例：批改：題目文字 我的答案：你的作答\n（電腦可分行寫：第一行「批改：題目文字」，下一行「答案：你的作答」）"


def _parse_grade_request(message):
    """Parse only explicit essay-grading requests; return (question, answer) or format error."""
    if not _GRADE_INTENT.search(message):
        return None
    start = _GRADE_START.match(message)
    if not start:
        return (None, None)
    body = message[start.end():]
    # a line-start 「答案：」 beats an inline 「我的答案：」 the question itself may quote
    answer_marker = _GRADE_ANSWER_LINE.search(body) or _GRADE_ANSWER.search(body)
    if not answer_marker:
        return (None, None)
    question, answer = body[:answer_marker.start()].strip(), body[answer_marker.end():].strip()
    return (question, answer) if question and answer else (None, None)


# Guard common compounds so only connector uses of these single characters split subjects.
_ESSAY_PAIR_CONNECTOR = re.compile(
    r"\s*(?:(?<!涉)(?<!以)及(?![時於以])|(?<!參)(?<!給)與(?!其)|和(?!解)|暨|、)\s*"
)
_ESSAY_ARTICLE_REFERENCE = re.compile(r"第\s*\d+(?:[-－]\d+)?\s*條")
# Only ids the layout service actually creates (ans_<uuid>) are signed or trusted.
_ANSWER_ID = re.compile(r"^ans_[A-Za-z0-9-]{1,100}$")
_ESSAY_TOKEN = re.compile(r"(?m)^擬答編號：(ans_[A-Za-z0-9-]{1,100}\.[0-9a-f]{16})$")
_ESSAY_REVISION_POINTER = re.compile(
    r"這篇|這份|剛才|剛剛|上面|擬答|全文|整篇|這段|這節|第\s*[0-9０-９一二三四五六七八九十]+\s*[節段點]|開頭|結語")
_ESSAY_REVISION_VERB = re.compile(
    r"縮短|精簡|寫短|短一點|長一點|加長|擴充|補充|補上|改寫|改成|換成|刪掉|刪除|調整|重寫")
_ESSAY_REVISION_SIMPLE = re.compile(r"^(?:縮短|精簡|寫短|短一點|長一點|加長|重寫|改寫)(?:一點)?$")
_ESSAY_QUESTION = re.compile(r"什麼|哪些|為何|為什麼|如何|怎麼|是否|嗎|呢")
_ESSAY_GRADING = re.compile(r"批改|打分|評分|給分")
# shortcut: an unset RAG_ESSAY_REVISION_KEY signs 擬答編號 with a per-process secret, so a Space
# restart invalidates old tokens together with the answers the layout service drops on its own
# restart; set the variable to keep tokens valid across restarts.
_REVISION_KEY = secrets.token_bytes(32)
_NAMED_LAW = re.compile(r"(?:法|條例|通則|規則|辦法|細則|標準)\s*第")
# 「那如果我拒絕呢？」「機車也一樣嗎」「第一題答案是B對嗎」 lean on the previous question for
# their topic; searched alone they match unrelated articles (民法 for 拒絕).
_FOLLOW_UP = re.compile(
    r"^\s*(?:那|如果|假如|萬一|要是|為什麼|為何|所以|可是|但是|不過|還有|然後|另外|再|也|舉(?:個|例)"
    r"|請?(?:再|改|換|用|寫)|可以(?:再|寫|說|講|舉|簡|詳|改|換|用))"
    r"|也一樣|也可以|也要|這樣|那樣|上述|剛才|剛剛|上一題|這題|那題|第\s*[一二三四五六七八九十0-9０-９]+\s*題")
_LAW_WORD = re.compile(r"法|條例|通則|規則|辦法|細則|標準")
# 「出三題考我」「考考我」「給我5題練習」: the answer is asked to hold the answers back, so must the sources.
_QUIZ = re.compile(
    r"(?<![參思報])考(?:考)?我(?!們)|測驗我|(?:出|給我|來)\s*(?:[一二兩三四五六七八九十百千幾0-9０-９]+|全部|所有)的?\s*[個道]?\s*"
    r"(?:選擇|申論|練習|模擬|測驗|考古|考|試)?\s*題|(?:不要|先別|別|不用)先?(?:給|公布|告訴|說|講)?我?答案")
# What is left of a quiz request once its topic is taken out. Any leftover word ("…法的選擇題") makes the
# keyword phrase match fail, and vector search alone then returned English cloze questions.
_QUIZ_START = re.compile(r"^\s*(?:請\s*)?(?:給我|出(?![境入國庭獄生租版賣席])|來(?![臺台源電]))\s*")
_QUIZ_USING = re.compile(r"^\s*(?:請|麻煩|幫我)*用(?!槍|警械)(.+?)(?:給我|來|幫我)?(?=(?:出|考)\S{0,3}?題)")
_QUIZ_VERB = re.compile(
    r"(?:請|麻煩|可以|能不能|再|幫我|給我|讓我)*(?:出|給我|來|做|練|考我)\s*"
    r"(?=(?:[0-9０-９]+|[一二兩三四五六七八九十百千幾]{1,5}|全部|所有)的?\s*[個道]?\s*"
    r"(?:選擇|申論|練習|模擬|測驗|考古|考|試)?\s*題)")
_QUIZ_KIND = re.compile(
    r"的?(?:(?:單一?選擇?|選擇|練習|複習|模擬考?|測驗|(?<![家察特高普初國])考試|小考)\s*(?:試題|考題|題目|題)"
    r"|幾\s*[個道]?\s*題)")
_QUIZ_LOOSE_COUNT = re.compile(r"(?<![第0-9０-９])(?:出|給我|來)?(?:[0-9０-９]+|[一二兩三四五六七八九十]{1,3})\s*道")
# 想像競合, 請求權, 要件, 從刑, 再審 and 就業歧視 are topics, not ways of asking
_QUIZ_LEAD = re.compile(
    r"^(?:請問|請(?![求願假託])|麻煩|幫我|給我|讓我|[你您](?=可以|能|想|要|幫)|可以|我(?=想|要)|想(?!像)要?"
    r"|要(?=練|複習|考)|(?<=[想要改換])考(?![試績核量選古評])|那麼?|改(?=考)|改[成為]|換(?=考)|換[成到]"
    r"|再(?=考|出|來|給)|從(?!刑(?![事法])|[犯業屬])|根據|就(?![業學醫])|練習|複習|一下"
    r"|有關|關於|針對|只要|(?:主題|範圍|科目)(?:是|為)|的)+")
# whole words left over that name no topic (隨機殺人 and 任意性 stay topics)
_QUIZ_FILLER = re.compile(
    r"(?:題|先|考|要考|你|您|我|可以|能|嗎|隨便|隨機|任意|都可以|再|繼續|一次|再?一輪|下|換|換一批|改|啊|別的|其他"
    r"|不一樣|不同|不重複|難一點|簡單一點)(?:的|嗎)?")
# 「換警察職權行使法考我5題」: a bare 換/改 right before a topic, once the asking words are gone
_QUIZ_SWITCH = re.compile(r"^(?:換|改)(?=.{2,}(?:法|條例|通則|規則|辦法|細則|標準)$)")
_QUIZ_TAIL = re.compile(
    r"(?:(?:給我|讓我)?(?:來)?(?:練習|練練|複習|考考看|試試看?)|給我|讓我)?(?:一下|吧|好嗎|好不好|可以嗎|嗎|嘛|啊|好了|謝謝|啦|喔)*$")
_QUIZ_ABOUT = re.compile(r"(?:相關|有關|方面)?的?$")
# printed under a quiz: it picks the questions, so grading and 「第3題為什麼」 find the same ones again
_QUIZ_SEED = re.compile(r"(?m)^測驗編號：([0-9a-f]{8})$")
_QUIZ_POOL = 40
# 「第3題為什麼是B」「題3呢」 after a quiz; 「第3題…」 with a whole new question behind it is not one
_QUIZ_ITEM = re.compile(
    r"^\s*(?:(?:那|請問|想問|我想問|請|麻煩|幫我|可以|可不可以|能不能|再|解釋|解析|說明|講解|為什麼|為何)\s*)*"
    r"(?:第\s*([0-9０-９]{1,2}|[一二三四五六七八九十]{1,3})\s*題|[\[［【]?題\s*([0-9０-９]{1,2})[\]］】]?)")
_WITHHOLD_ANSWER = re.compile(
    r"提示|(?<!怎麼)(?<!為什麼)(?:不要|先別|別|不用|不)(?:先|直接)?(?:給|公布|告訴|說|講|透露|看)?我?(?:出)?(?:正確)?答案")
_QUIZ_ITEM_NUMBER = re.compile(r"第\s*[0-9０-９一二三四五六七八九十]{1,3}\s*題|題\s*[0-9０-９]")
_LAW_STATUS = "⚠️ 條文狀態："
_QUIZ_NO_TOPIC = "想考哪個主題？請把主題一起寫出來，例如：考我5題刑事訴訟法"
_ANSWER_LINES = ("答案：", "注意：", "考選部答案 PDF：", "原始答案 PDF：", "更正查詢：")
# Exam years (民國 90–119, or 西元 2011–2030): "112年", "99年", "110到112年", "111、112年", "2023年".
# "112年以前" is open-ended, "3年以下" is not a year, and "95年修正" or "112年1月1日施行" dates a law,
# so none filters.
_YEAR_NUMBER = r"(?:9\d|1[01]\d|20[1-3]\d)"
_YEAR_JOIN = r"到|至|~|～|-|－|、|,|，|和|與|及"
_LAW_DATE = r"修正|修訂|修改|修法|增訂|訂定|制定|公布|發布|頒布|施行|生效|三讀|通過"
# one way to read each space ("(?:年\s*)?", not "年?\s*"): the ambiguous form backtracked for seconds
_EXAM_YEARS = re.compile(
    rf"(?<!\d)(?:民國\s*)?({_YEAR_NUMBER}(?:\s*(?:年\s*)?(?:{_YEAR_JOIN})\s*{_YEAR_NUMBER})*)\s*年度?"
    rf"(?!度?\s*(?:以前|之前|以後|之後|以來|起|至今|迄今|前|後|代|{_LAW_DATE}"
    rf"|\d{{1,2}}\s*月(?:\s*\d{{1,2}}\s*日)?\s*(?:{_LAW_DATE})))")
_YEAR_STEP = re.compile(rf"({_YEAR_NUMBER})|(到|至|~|～|-|－)")
# "那113年跟剛才比較呢" still needs the earlier year
_COMPARE = re.compile(r"比較|相比|對照|差異|差別|不同|一樣")
_NO_YEAR = "考題資料中沒有"
# 「列出20題」「出十題考我」「全部列出」 pick how many questions to retrieve; "第3題" points at one.
# 30 real questions plus 3 articles measured 6.5k-10k chars, inside answer.py's 12k-char context.
MAX_QUESTIONS = 30
_RETRY_PREFIX = "再考一次："
_QUESTION_ID = re.compile(r"[0-9a-f]{16}")
_COUNT = re.compile(
    r"(?<![第0-9０-９一二兩三四五六七八九十百千])(?<!第\s)"
    r"([0-9０-９]+|[一二兩三四五六七八九十百千]{1,5})\s*[個道]?\s*"
    r"(?:選擇|申論|練習|模擬|測驗|考古|考|試)?\s*題|(?:全部|所有)的?(?:考古題|考題|試題|題目)|全部列出|列出全部")
_TOO_MANY = f"一次最多列出 {MAX_QUESTIONS} 題"
# Words that ask for a list rather than name a topic. Keyword search matches the whole text as one
# phrase, so "列出警察職權行使法的考題" finds nothing while "警察職權行使法" finds every question on it.
_LISTING = re.compile(
    r"(?:請|幫我|麻煩)?列出|(?:考了|考過|出了|出過|有)(?:哪些|什麼|甚麼|那些)(?:考古題|考題|試題|題目|題)"
    # "特考題目" is 特考 + 題目, not 特 + 考題
    r"|的?(?:考古題|歷屆試題|(?<![特高普初國])考題|試題|題目)(?:有哪些)?")
_CHINESE_DIGITS = {**{digit: value for value, digit in enumerate("零一二三四五六七八九")}, "兩": 2}


def _requested_count(query):
    """How many questions the user asked for; None when they did not say."""
    # the last one wins: a follow-up "再出3題" or "不要全部列出，只要3題" overrides what came before
    found = None
    for found in _COUNT.finditer(query):
        pass
    if not found:
        return None
    number = found.group(1)
    if not number:
        return MAX_QUESTIONS + 1  # 「全部」: as many as allowed, and say where it stopped
    if number.isdigit():
        return int(number) or None
    if "百" in number or "千" in number:
        return MAX_QUESTIONS + 1
    tens, ten, ones = number.partition("十")
    if not ten:
        return _CHINESE_DIGITS.get(number) if len(number) == 1 else None
    if len(tens) > 1 or len(ones) > 1:
        return None
    return (_CHINESE_DIGITS.get(tens, 1) if tens else 1) * 10 + (_CHINESE_DIGITS.get(ones, 0) if ones else 0)


def _exam_years(query):
    years = set()
    for group in _EXAM_YEARS.findall(query):
        previous, ranged = None, False
        for number, dash in _YEAR_STEP.findall(group):
            if dash:
                ranged = True
                continue
            year = int(number) - 1911 if int(number) > 1000 else int(number)
            years.update(range(min(previous, year), max(previous, year) + 1)
                         if ranged and previous else {year})
            previous, ranged = year, False
    return years


# Exam-track aliases -> index categories. The index carries most tracks under both an old
# and a new name (the same exam was catalogued twice), so an alias always yields the pair.
# Deliberately conservative: bare 行政/刑事/消防/交通/移民/法律/公共/鑑識 are subjects and
# law names (行政法, 刑事訴訟法, 消防法, 道路交通管理處罰條例, 入出國及移民法), never tracks.
_CATEGORY_ALIASES = {
    "行政警察學系": {"行政警察", "行政警察學系"},
    "行政警察": {"行政警察", "行政警察學系"},
    "外事警察學系": {"外事警察", "外事警察學系"},
    "外事警察": {"外事警察", "外事警察學系"},
    "刑事警察學系": {"刑事警察", "刑事警察學系"},
    "刑事警察": {"刑事警察", "刑事警察學系"},
    "公共安全學系社安組": {"公共安全", "公共安全學系社安組"},
    "公共安全學系情報組": {"公共安全學系情報組"},
    "公共安全學系": {"公共安全", "公共安全學系社安組", "公共安全學系情報組"},
    "社安組": {"公共安全", "公共安全學系社安組"},
    "情報組": {"公共安全學系情報組"},
    "國安特考": {"公共安全學系情報組"},
    "情報人員": {"公共安全學系情報組"},
    "犯罪防治學系預防組": {"犯罪防治預防組", "犯罪防治學系預防組"},
    "犯罪防治預防組": {"犯罪防治預防組", "犯罪防治學系預防組"},
    "預防組": {"犯罪防治預防組", "犯罪防治學系預防組"},
    "犯罪防治學系矯治組": {"犯罪防治矯治組", "犯罪防治學系矯治組"},
    "犯罪防治矯治組": {"犯罪防治矯治組", "犯罪防治學系矯治組"},
    "矯治組": {"犯罪防治矯治組", "犯罪防治學系矯治組"},
    "監獄官": {"犯罪防治矯治組", "犯罪防治學系矯治組"},
    "犯罪防治學系": {"犯罪防治預防組", "犯罪防治學系預防組", "犯罪防治矯治組", "犯罪防治學系矯治組"},
    "消防警察": {"消防警察", "消防學系"},
    "消防學系": {"消防警察", "消防學系"},
    "交通警察交通組": {"交通警察交通組", "交通學系交通組"},
    "交通學系交通組": {"交通警察交通組", "交通學系交通組"},
    "交通組": {"交通警察交通組", "交通學系交通組"},
    "交通警察電訊組": {"交通警察電訊組", "交通學系電訊組"},
    "交通學系電訊組": {"交通警察電訊組", "交通學系電訊組"},
    "電訊組": {"交通警察電訊組", "交通學系電訊組"},
    "交通警察": {"交通警察交通組", "交通學系交通組", "交通警察電訊組", "交通學系電訊組"},
    "交通學系": {"交通警察交通組", "交通學系交通組", "交通警察電訊組", "交通學系電訊組"},
    "資訊管理學系": {"資訊管理", "資訊管理學系"},
    "資訊管理": {"資訊管理", "資訊管理學系"},
    "資管": {"資訊管理", "資訊管理學系"},
    "鑑識科學學系": {"鑑識科學", "鑑識科學學系"},
    "鑑識科學": {"鑑識科學", "鑑識科學學系"},
    "刑事鑑識": {"鑑識科學", "鑑識科學學系"},
    "國境警察學系境管組": {"國境警察", "國境警察學系境管組"},
    "國境警察學系移民組": {"國境警察學系移民組"},
    "國境警察學系": {"國境警察", "國境警察學系境管組", "國境警察學系移民組"},
    "國境警察": {"國境警察", "國境警察學系境管組"},
    "境管組": {"國境警察", "國境警察學系境管組"},
    "移民組": {"國境警察學系移民組"},
    "移民特考": {"國境警察學系移民組"},
    "移民行政": {"國境警察學系移民組"},
    "水上警察學系": {"水上警察", "水上警察學系"},
    "水上警察": {"水上警察", "水上警察學系"},
    "水警": {"水上警察", "水上警察學系"},
    "警察法制": {"警察法制", "法律學系"},
    "法律學系": {"警察法制", "法律學系"},
    "行政管理學系": {"行政管理", "行政管理學系"},
    "行政管理": {"行政管理", "行政管理學系"},
    "行管": {"行政管理", "行政管理學系"},
    "公共安全": {"公共安全", "公共安全學系社安組"},
    "犯罪防治": {"犯罪防治預防組", "犯罪防治學系預防組", "犯罪防治矯治組", "犯罪防治學系矯治組"},
    "國境警察移民組": {"國境警察學系移民組"},
    "國境移民組": {"國境警察學系移民組"},
    "公共安全情報組": {"公共安全學系情報組"},
    "公安情報組": {"公共安全學系情報組"},
}
# 「外事類科」「國境類科」: the bare word is a subject, but followed by 類科 it can only be a track.
for _short, _alias in (("行政", "行政警察"), ("外事", "外事警察"), ("刑事", "刑事警察"), ("消防", "消防警察"),
                       ("交通", "交通警察"), ("資管", "資管"), ("鑑識", "鑑識科學"), ("國境", "國境警察"),
                       ("水上", "水上警察"), ("法制", "警察法制"), ("行管", "行管"), ("移民", "移民組"),
                       ("情報", "情報組"), ("社安", "社安組"), ("公安", "社安組"), ("矯治", "矯治組"),
                       ("預防", "預防組")):
    _CATEGORY_ALIASES[_short + "類科"] = _CATEGORY_ALIASES[_alias]
# These are also ordinary terms (行政警察與司法警察之區別, 交通警察的職權): they name a track only
# in a question about exam papers.
_GENERIC_TRACKS = {"行政警察", "外事警察", "刑事警察", "消防警察", "交通警察", "資訊管理", "鑑識科學",
                   "刑事鑑識", "國境警察", "水上警察", "警察法制", "行政管理", "移民行政", "公共安全", "犯罪防治"}
_TRACK_CONTEXT = re.compile(
    r"考題|題目|試題|考古|考過|考了|出過|列出|考我|出題|類科|學系|特考|考試|"
    r"[0-9０-９一二兩三四五六七八九十]+\s*[道個]?\s*題")
# Longest alias wins at each position: 國境警察學系移民組 stays 移民組, not 國境警察+移民組.
_CATEGORY_PATTERN = re.compile(
    "|".join(sorted(map(re.escape, _CATEGORY_ALIASES), key=len, reverse=True)))


def _category_matches(query):
    context = _TRACK_CONTEXT.search(query)
    # 性侵害犯罪防治法、公共安全罪 name a law or crime, not a track
    return [match for match in _CATEGORY_PATTERN.finditer(query)
            if match.group() not in _GENERIC_TRACKS
            or (context and not re.match(r"法|條例|罪", query[match.end():]))]


def _exam_categories(query):
    """The index categories the query names; empty when it names none or only subjects."""
    found = set()
    for match in _category_matches(query):
        found.update(_CATEGORY_ALIASES[match.group()])
    return found


_FREQUENCY_WORDS = re.compile(r"最常考|常考|熱門考點|熱門考法|出題頻率|考最多|考過幾次|考了幾次|出題最多|頻率")
_RECENT_YEARS = re.compile(r"近\s*([0-9０-９一二兩三四五六七八九十]+)\s*年")


def _frequency_law(query):
    if not _FREQUENCY_WORDS.search(query):
        return None
    return last_named_law(query, _essay_law_names(), _essay_law_aliases())


def _frequency_inputs(law_name, query):
    years = None
    recent = _RECENT_YEARS.search(query)
    if recent:
        raw = recent.group(1).translate(str.maketrans("０１２３４５６７８９", "0123456789"))
        number = int(raw) if raw.isdigit() else _requested_count(raw + "題")
        if number and number > 0:
            appearances = (json.loads(row[0]).get("appears_in", [])
                           for row in retriever.connection.execute("SELECT doc_json FROM questions"))
            latest = max((int(item["year"]) for items in appearances for item in items
                          if str(item.get("year", "")).isdigit()), default=None)
            if latest is not None:
                years = set(range(latest - number + 1, latest + 1))
    return retriever.article_frequency(law_name, years=years,
                                       categories=_exam_categories(query) or None, limit=10), years


def _frequency_reply(query, law_name, stats, years):
    if not stats:
        return [{"role": "assistant", "content": "目前沒有這部法規的出題統計。"}]
    lines = [f"{law_name}出題頻率（前 {len(stats)} 條）"]
    for index, item in enumerate(stats, 1):
        distribution = "、".join(f"民國{year}年 {count} 題" for year, count in
                                  sorted(item["year_distribution"].items(), key=lambda pair: int(pair[0])))
        lines.append(f"{index}. {item['article_no']}：{item['count']} 題；{distribution or '年度未提供'}")
        samples = []
        seen_questions = set()
        for question in item["questions"]:
            if question["question_id"] not in seen_questions:
                samples.append(question)
                seen_questions.add(question["question_id"])
            if len(samples) == 2:
                break
        for question in samples:
            fields = (f"{question['year']}年" if question.get("year") is not None else None,
                      question.get("category"), question.get("subject"),
                      f"第{question['number']}題" if question.get("number") is not None else None,
                      question["question_id"])
            lines.append("   " + "／".join(str(value) for value in fields if value))
    window = f"民國{min(years)}–{max(years)}年" if years else "索引全部年度"
    categories = _exam_categories(query)
    lines.append(f"統計範圍：{window}；類科：{'、'.join(sorted(categories)) if categories else '不限'}。")
    lines.append("對應方式：明寫條號或向量相近（門檻 0.80）；人工抽樣約 94% 準確，可能有誤差。")
    report = "\n".join(lines)
    context = [{"law_name": law_name, "article_no": item["article_no"], "content": item["content"],
                "count": item["count"], "year_distribution": item["year_distribution"],
                "status_note": item.get("status_note")} for item in stats]
    try:
        answer = _cached_chat_answer(
            "根據提供的條文內容與出題統計，寫一段 100–200 字的考點摘要。只能引用統計中已有的數字；"
            "不得增加、推算或猜測數字，也不要重述次數。", [], context, use_cache=False)
        summary = str(answer.get("grounded") or "").strip() if answer.get("status") == "ok" else ""
        if 100 <= len(summary) <= 200 and not re.search(r"\d|[０-９]", summary):
            report += "\n\n考點摘要：" + _safe_model_text(summary)
    except Exception:
        pass
    messages = [{"role": "assistant", "content": report}]
    sources = _chat_sources([], stats)
    if sources:
        messages.append(sources)
    return messages


def _named_categories(query):
    """The category words as the user wrote them, for 「考題資料中沒有…」 messages."""
    return "、".join(dict.fromkeys(match.group() for match in _category_matches(query)))


def _drop_filters(text, categories=True):
    """The text without its year and track words, and without the 的/和 or 那…呢 left around them."""
    if categories:
        # the whole question already settled that these are tracks; the listing words are gone here
        spans = [match.span() for match in _CATEGORY_PATTERN.finditer(text)
                 if not re.match(r"法|條例|罪", text[match.end():])]
        for start, end in reversed(spans):
            text = text[:start] + "\x00" + text[end:]
    text = _EXAM_YEARS.sub("\x00", text)
    # 「行政警察的和解考題」 keeps 和解: only a connector right before a filter, or 的 right after it, goes
    text = re.sub(r"(?:以及|[與和及、，,])?\x00的?", " ", text)
    text = re.sub(r"[？?！!。]", " ", text)
    return " ".join(re.sub(r"(?<!\S)[那呢嗎吧啊]+(?!\S)", " ", text).split())


_ESSAY_LEGAL_TOPIC = re.compile(
    r"行政罰|刑罰|刑法|行政處分|處分|撤銷|廢止|強制|羈押|保護令|原則|"
    r"管束|臨檢|拘提|逮捕|搜索|扣押|罰鍰|裁罰|正當程序"
)
_ESSAY_SUBJECT_CONTEXT = re.compile(
    r"行政罰|刑罰|刑法|行政處分|比例原則|信賴保護|羈押|保護令|強制|"
    r"管束|臨檢|拘提|逮捕|搜索|扣押|罰鍰|裁罰"
)
_ESSAY_OBJECT_PREFIX = re.compile(
    r"^\s*(?:就[^，,]{1,40}(?:而言|來說)[，,]\s*|試述|試論|試說明|試比較|"
    r"試|請|論|比較|對照|說明|論述|分析|探討)\s*"
)
_answer_lock = Lock()
_ANSWER_CACHE_SECONDS = 3600
_ANSWER_CACHE_MAX = 500
# 教育部標準楷書 5.1, unmodified: the only font the essay server accepts for the 165 answer sheet
_PAPER_FONT_SHA256 = "e2b6b1bd1d6303672a68d5057a1f1e4b5361e3d8842373ff3bd1c71fb9ea9b98"


def _paper_font(work):
    """Copy the owner-configured 165 answer-sheet font into work; None unless it is the exact file."""
    source = (os.environ.get("RAG_ESSAY_PAPER_FONT") or "").strip()
    if not source:
        return None
    try:
        if source.startswith(("https://", "http://")):
            with urlopen(source, timeout=120) as response:
                data = response.read()
        else:
            path = Path(source)
            data = (path if path.is_absolute() else HERE / path).read_bytes()
        fonts = [data]
        if data[:2] == b"PK":  # the official download is a zip
            archive = zipfile.ZipFile(io.BytesIO(data))
            fonts = (archive.read(name) for name in archive.namelist()
                     if name.lower().endswith(".ttf"))
        for font in fonts:
            if hashlib.sha256(font).hexdigest() == _PAPER_FONT_SHA256:
                target = work / "edukai-5.1.ttf"
                target.write_bytes(font)
                return target
        print("165 原稿紙未啟用：字型檔不是教育部標準楷書 5.1")
    except Exception as exc:
        print(f"165 原稿紙未啟用：{type(exc).__name__}")
    return None


def _start_essay_mcp():
    global ESSAY_LOCAL
    ESSAY_LOCAL = None
    process = None

    def terminate_process():
        if process is not None:
            try:
                process.terminate()
            except Exception:
                pass

    try:
        configured_dir = (os.environ.get("RAG_ESSAY_MCP_DIR") or "").strip()
        if not configured_dir or os.environ.get("RAG_ESSAY_MCP_URL"):
            return None
        source = Path(configured_dir)
        if not source.is_absolute():
            source = HERE / source
        if not (source / "dist" / "src" / "index.js").is_file():
            print("申論排版服務未啟動：找不到 dist/src/index.js")
            return None

        node = shutil.which("node")
        npm = shutil.which("npm")
        if not node or not npm:
            print("申論排版服務未啟動：找不到 node 或 npm")
            return None

        work = Path(tempfile.mkdtemp(prefix="essay-")).resolve()
        if (source / "node_modules").is_dir():
            run_dir = source
        else:
            run_dir = work / "app"
            shutil.copytree(source, run_dir)

        child_env = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                        "SYSTEMROOT", "TEMP", "TMP")
            if key in os.environ
        }
        if run_dir == work / "app":
            subprocess.run(
                [npm, "ci", "--omit=dev", "--no-audit", "--no-fund", "--ignore-scripts"],
                cwd=run_dir, env=child_env, check=True, timeout=600,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

        answers = work / "answers"
        exports = work / "exports"
        answers.mkdir()
        exports.mkdir()
        paper_font = _paper_font(work)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        token = secrets.token_urlsafe(32)
        child_env.update({
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "MCP_AUTH_TOKEN": token,
            "ESSAY_PUBLIC_BASE_URL": origin,
            "ESSAY_MCP_ANSWER_DIR": str(answers),
            "ESSAY_MCP_EXPORT_DIR": str(exports),
            "ESSAY_MCP_PDF_FONT": "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "ESSAY_MCP_PDF_BOLD_FONT": "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        })
        if paper_font:
            child_env["ESSAY_MCP_PAPER_FONT"] = str(paper_font)
        process = subprocess.Popen(
            [node, "dist/src/index.js"], cwd=run_dir, env=child_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        atexit.register(process.terminate)

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                terminate_process()
                return None
            try:
                with urlopen(origin + "/health", timeout=2) as response:
                    ready = response.getcode() == 200
            except Exception:
                ready = False
            if ready:
                folder = work / "downloads"
                folder.mkdir()
                try:
                    os.environ["RAG_ESSAY_MCP_URL"] = origin + "/mcp"
                    os.environ["RAG_ESSAY_MCP_TOKEN"] = token
                    if paper_font:
                        os.environ.setdefault("RAG_ESSAY_TEMPLATE", "police_information_essay_165")
                except Exception:
                    os.environ.pop("RAG_ESSAY_MCP_URL", None)
                    os.environ.pop("RAG_ESSAY_MCP_TOKEN", None)
                    raise
                ESSAY_LOCAL = (origin, folder.resolve())
                return ESSAY_LOCAL
            time.sleep(0.5)
        terminate_process()
        return None
    except Exception as exc:
        terminate_process()
        os.environ.pop("RAG_ESSAY_MCP_URL", None)
        os.environ.pop("RAG_ESSAY_MCP_TOKEN", None)
        print(f"申論排版服務未啟動：{type(exc).__name__}")
        return None


def _public_essay_url(url, format_name):
    if ESSAY_LOCAL is None:
        return url
    try:
        if format_name not in ("pdf", "docx"):
            return ""
        origin, folder = ESSAY_LOCAL
        source_url = str(url or "")
        match = re.fullmatch(
            rf"{re.escape(origin)}/downloads/([0-9a-f-]{{36}})/([^/?#]+)",
            source_url,
        )
        if not match:
            return ""
        handle, filename = match.groups()
        if ".." in filename:
            return ""
        with urlopen(source_url, timeout=30) as response:
            content = response.read(20_000_001)
        if len(content) > 20_000_000:
            return ""
        target = folder / handle / f"申論擬答.{format_name}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        # shortcut: 複製出來的檔案不會過期，Space 重啟才清掉；upgrade: 用量大時加清理。
        base = (f"https://{os.environ['SPACE_HOST']}" if os.environ.get("SPACE_HOST")
                else f"http://127.0.0.1:{os.environ.get('RAG_PORT', '7860')}")
        return f"{base}/gradio_api/file={target.as_posix()}"
    except Exception:
        return ""


def _answer_limit():
    """Hourly cap on model calls; None (variable unset) means unlimited."""
    value = (os.environ.get("RAG_LLM_MAX_PER_HOUR") or "").strip()
    if not value:
        return None
    try:
        return max(0, int(value))
    except ValueError:
        return 30


def _decode_ocr_image(image_data_url):
    match = _OCR_DATA_URL.fullmatch(image_data_url) if isinstance(image_data_url, str) else None
    if not match:
        raise ValueError("圖片格式不支援，請選擇 JPEG、PNG 或 WEBP 圖片")
    encoded = match.group(2)
    if len(encoded) > 4 * ((_OCR_MAX_BYTES + 2) // 3):
        raise ValueError("圖片不得超過 5 MB")
    try:
        image = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error):
        raise ValueError("圖片資料格式錯誤") from None
    if len(image) > _OCR_MAX_BYTES:
        raise ValueError("圖片不得超過 5 MB")
    mime = match.group(1)
    valid = (
        image.startswith(b"\xff\xd8\xff") if mime == "jpeg" else
        image.startswith(b"\x89PNG\r\n\x1a\n") if mime == "png" else
        len(image) >= 12 and image.startswith(b"RIFF") and image[8:12] == b"WEBP"
    )
    if not valid:
        raise ValueError("圖片內容與檔案格式不符或無法辨識")
    return image


def _recognize_image(image_data_url, *, client=None):
    try:
        _decode_ocr_image(image_data_url)
    except ValueError as error:
        return {"ok": False, "text": "", "message": str(error)}

    providers = _chat_providers()
    if not providers:
        return {"ok": False, "text": "", "message": "AI 尚未設定，暫時無法辨識圖片"}
    try:
        timeout = float(os.environ.get("RAG_LLM_TIMEOUT", "180"))
        if timeout <= 0:
            raise ValueError
    except ValueError:
        return {"ok": False, "text": "", "message": "AI 逾時設定無效"}

    ticket = (time.monotonic(), object())
    limit = _answer_limit()
    with _answer_lock:
        cutoff = ticket[0] - _ANSWER_CACHE_SECONDS
        while _answer_requests and _answer_requests[0][0] <= cutoff:
            _answer_requests.popleft()
        if limit is not None and len(_answer_requests) >= limit:
            return {"ok": False, "text": "", "message": "辨識次數已達上限，請稍後再試"}
        if limit is not None:
            _answer_requests.append(ticket)

    messages = [
        {"role": "system", "content": _OCR_SYSTEM_PROMPT},
        {"role": "user", "content": [
            {"type": "text", "text": "請逐字辨識這張圖片中的文字。"},
            {"type": "image_url", "image_url": {"url": image_data_url, "detail": "high"}},
        ]},
    ]
    try:
        text, reason = _complete_text(messages, providers, client, timeout)
    except Exception as error:
        print(f"image OCR failed: {type(error).__name__}", file=sys.stderr)
        text, reason = "", "AI 辨識暫時失敗，請稍後再試"
    if not text:
        with _answer_lock:
            try:
                _answer_requests.remove(ticket)
            except ValueError:
                pass
        return {"ok": False, "text": "", "message": reason or "AI 辨識暫時失敗，請稍後再試"}
    text = text.strip()[:2000]
    if text == "無法辨識題目":
        return {"ok": False, "text": "", "message": text}
    return {"ok": True, "text": text, "message": "辨識完成"}


def ocr_image(image_data_url):
    return _recognize_image(image_data_url)


def index_path():
    local = os.environ.get("RAG_INDEX_PATH")
    if local:
        path = Path(local)
        if not path.is_file():
            raise ValueError(f"索引不存在：{path}")
        return path
    repo = os.environ.get("HF_DATASET_REPO")
    if not repo:
        raise ValueError("請設定公開 Dataset 的 HF_DATASET_REPO，或設定本機 RAG_INDEX_PATH")
    from huggingface_hub import hf_hub_download
    # Right after a dataset publish the Space has twice got a resolve response without
    # X-Repo-Commit and crashed at startup, while the same request elsewhere succeeded.
    for attempt in range(6):
        try:
            return Path(hf_hub_download(repo, "index-bge-m3.sqlite", repo_type="dataset",
                                        local_dir=ROOT / ".space-data", token=False))
        except Exception as error:
            if attempt == 5:
                raise
            print(f"索引下載失敗，{15 * (attempt + 1)} 秒後重試：{type(error).__name__}", flush=True)
            time.sleep(15 * (attempt + 1))


def initialize(db):
    global retriever, options, mode, law_k, law_min_score
    import torch
    torch.set_num_threads(2)
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path)
    parser.add_argument("--mode", default="hybrid")
    parser.add_argument("--law-k", type=int, default=3)
    add_search_arguments(parser)
    args = parse_search_args(parser, ["--profile", str(ROOT / "rag/bench_report.json"), "--db", str(db)])
    if args.use_reranker:
        raise ValueError("此介面不支援需要重排模型的 profile")
    instance = Retriever(args.db, device="cpu")
    try:
        if instance.meta.get("model") != "BAAI/bge-m3":
            raise ValueError("索引模型與 BGE-M3 profile 不符")
        instance._load_vectors()
        instance.search("警察", k=1, mode=args.mode, **search_arguments(args))
    except BaseException:
        instance.close()
        raise
    if args.law_k < 0:
        instance.close()
        raise ValueError("--law-k 不可小於 0")
    retriever, options, mode, law_k = instance, search_arguments(args), args.mode, args.law_k
    law_min_score = args.law_min_vector_score


def _render_questions(results, *, include_notice=True, include_numbers=False, hide_answers=False,
                      include_ids=False):
    lines = []
    if not results:
        return "查無符合題目。"
    if include_notice and any(item.get("low_confidence") for item in results):
        lines.extend([escape(LOW_CONFIDENCE_NOTICE), ""])
    for index, item in enumerate(results, 1):
        if include_numbers:
            lines.append(escape(f"[題{index}]"))
        for position, line in enumerate(format_results([item], include_notice=False).splitlines()):
            if position == 0:
                # the CLI header carries the internal question id; readers only need the kind of question
                kind = {"choice": "選擇題", "essay": "申論題"}.get(item.get("type"), "")
                if include_numbers:
                    lines.extend([kind] if kind else [])
                    question_id = item.get("question_id")
                    if include_ids and isinstance(question_id, str) and _REPORT_ID.fullmatch(question_id):
                        lines.append(f"題目 ID：{question_id}")
                else:
                    lines.append(escape(f"{index}. {kind}".rstrip()))
                continue
            if hide_answers and line.startswith(_ANSWER_LINES):
                continue
            line = line.replace("（完整內容見 --json）", "").replace("，詳見 --json 的 answer_conflicts", "")
            if line.startswith("題幹："):
                if item.get("passage"):
                    lines.append(escape("題組文章：" + " ".join(item["passage"].split())))
                lines.append(escape("題幹：" + " ".join(item.get("stem", "").split())))
                lines.extend(escape(f"({' '.join(str(key).split())}) {' '.join(str(value).split())}")
                             for key, value in sorted(item.get("options", {}).items()))
                continue
            if line == "更正查詢：" + MOEX_CORRECTION_INFO_URL:
                lines.append(f"更正查詢：[考選部考畢試題與更正答案查詢]({MOEX_CORRECTION_INFO_URL})")
                continue
            if line.startswith("考選部答案 PDF："):
                _, url = line.split("：", 1)
                if _is_official_exam_pdf(url):
                    safe_url = quote(url, safe=":/?&=%#-._~+;,")
                    lines.append(f"考選部答案 PDF：[開啟考選部官方答案]({safe_url})")
                else:
                    lines.append("考選部答案 PDF：非考選部官方答案")
                continue
            if line.startswith(("試題 PDF：", "原始答案 PDF：")):
                label, url = line.split("：", 1)
                if _is_official_exam_pdf(url, file_type="S" if label == "原始答案 PDF" else "Q"):
                    description = "開啟考選部原始試題" if label == "試題 PDF" else "開啟考選部原始答案（須另查更正）"
                    safe_url = quote(url, safe=":/?&=%#-._~+;,")
                    lines.append(f"{label}：[{description}]({safe_url})")
                    continue
                if label == "原始答案 PDF":
                    lines.append(f"{label}：" + ("未解析" if url == "未解析" else "非考選部原始答案"))
                    continue
                lines.append(f"{label}：" + ("未解析" if url == "未解析" else "非考選部試題"))
                continue
            lines.append(escape(line))
        lines.append("")
    return "  \n".join(lines)


def render_laws(laws, *, include_numbers=False):
    if not laws:
        return ""
    lines = ["## 相關現行條文"]
    for index, law in enumerate(laws, 1):
        if include_numbers:
            lines.extend(["", escape(f"[條{index}]")])
        title = escape(f"{law.get('law_name', '')} {law.get('article_no', '')}"
                       f"（法規最後修正：{format_law_modified_date(law.get('law_modified_date'))}）")
        lines.extend(["", title, "", escape(truncate_law_content(law.get("content", "")))])
        if law.get("status_note"):
            lines.extend(["", escape("⚠️ " + str(law["status_note"]))])
        url = law.get("url")
        if is_official_law_url(url):
            lines.extend(["", f"[全國法規資料庫]({quote(url, safe=':/?&=%#-._~+;,')})"])
    return "  \n".join(lines)


_REFERENCE_ORIGIN = "https://graceful-concha-f27741.netlify.app"


def _reference_url(value):
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("/"):
        value = _REFERENCE_ORIGIN + value
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname != "graceful-concha-f27741.netlify.app"
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            return None
    except ValueError:
        return None
    return quote(value, safe=":/?&=%#-._~+;,")


def render_references(refs, *, include_numbers=True):
    if not refs:
        return ""
    lines = ["## 參考資料（小飛象免費題庫）"]
    for index, item in enumerate(refs, 1):
        if include_numbers:
            lines.extend(["", escape(f"[參{index}]")])
        subject = _safe_model_text(item.get("subject")) or "科目未提供"
        details = [f"科目：{subject}"]
        topic = _safe_model_text(item.get("topic")).strip()
        year = item.get("year")
        if topic:
            details.append(f"主題：{topic}")
        if year is not None:
            details.append(f"年度：{_safe_model_text(year)}年")
        lines.extend(["", "；".join(details)])
        href = _reference_url(item.get("source_url"))
        if href:
            lines.extend(["", f"[開啟原始資料]({href})"])
    return "  \n".join(lines)


def render(results, *, include_notice=True, laws=None, refs=None):
    question_text = _render_questions(results, include_notice=include_notice)
    law_text = render_laws(laws or [])
    reference_text = render_references(refs or [])
    return "\n\n".join(part for part in (question_text, law_text, reference_text) if part)


def _essay_law_names():
    connection = getattr(retriever, "connection", None)
    # 那第7條呢 asks for these while chat() runs on its own thread; SQLite refuses every thread but the one that opened it
    if connection is not None and not getattr(_index_thread, "here", False):
        return executor.submit(_essay_law_names).result()
    if connection is None or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='law_articles'").fetchone():
        return ()
    return tuple(row[0] for row in connection.execute(
        "SELECT DISTINCT law_name FROM law_articles WHERE law_name IS NOT NULL"
    ))


def _essay_law_aliases():
    return law_aliases()


def _essay_law_spans(query, law_names):
    spans = []
    for name in sorted(set(law_names), key=len, reverse=True):
        start = query.find(name)
        while start >= 0:
            end = start + len(name)
            if all(end <= left or start >= right for left, right in spans):
                spans.append((start, end))
            start = query.find(name, end)
    return spans


def _essay_resolve_law(subject, law_names, aliases):
    matches = [(len(name), name) for name in law_names if name in subject]
    matches.extend((len(alias), law_name) for alias, law_name in aliases.items() if alias in subject)
    return max(matches, key=lambda match: (match[0], match[1]))[1] if matches else None


def _essay_has_law_anchor(subject, law_names, aliases):
    return bool(_essay_resolve_law(subject, law_names, aliases)
                or _ESSAY_ARTICLE_REFERENCE.search(subject)
                or _ESSAY_LEGAL_TOPIC.search(subject))


def _essay_has_subject_context(subject, law_names, aliases):
    prefix = re.split(r"之|的", subject, maxsplit=1)[0]
    return bool(_essay_resolve_law(prefix, law_names, aliases)
                or _ESSAY_SUBJECT_CONTEXT.search(prefix))


def _clean_essay_subject(subject):
    subject = subject.strip(" \t\r\n，,。；;：:？！?、")
    while prefix := _ESSAY_OBJECT_PREFIX.match(subject):
        subject = subject[prefix.end():]
    return subject.strip(" \t\r\n，,。；;：:？！?、")


def _essay_law_queries(query, law_names=None):
    law_names = tuple(law_names) if law_names is not None else _essay_law_names()
    aliases = _essay_law_aliases()
    law_spans = _essay_law_spans(query, (*law_names, *aliases))
    connectors = [match for match in _ESSAY_PAIR_CONNECTOR.finditer(query)
                  if not any(start <= match.start() < end for start, end in law_spans)]
    if not connectors:
        return [query]

    subjects = []
    start = 0
    for connector in connectors:
        subjects.append(_clean_essay_subject(query[start:connector.start()]))
        start = connector.end()
    subjects.append(_clean_essay_subject(query[start:]))
    if any(not subject for subject in subjects):
        return [query]

    last_law = None
    for index, subject in enumerate(subjects):
        found_law = _essay_resolve_law(subject, law_names, aliases)
        if found_law:
            last_law = found_law
            if found_law not in subject:
                alias = next((name for name, canonical in sorted(
                    aliases.items(), key=lambda item: (-len(item[0]), item[0]))
                    if canonical == found_law and name in subject), None)
                if alias:
                    subjects[index] = subject.replace(alias, found_law)
        elif last_law and _ESSAY_ARTICLE_REFERENCE.search(subject):
            subjects[index] = last_law + subject

    if (len(subjects) > 1
            and not any(_ESSAY_ARTICLE_REFERENCE.search(subject) for subject in subjects)):
        context = re.match(r"(?P<base>.+?)(?P<joiner>之|的)(?P<topic>[^之的]+)$", subjects[0])
        if context and _essay_has_law_anchor(context.group("base"), law_names, aliases):
            shared = context.group("base") + context.group("joiner")
            for index, subject in enumerate(subjects[1:], 1):
                if (not _essay_has_subject_context(subject, law_names, aliases)
                        and _ESSAY_LEGAL_TOPIC.search(subject)):
                    subjects[index] = shared + subject

    penal_code = aliases["刑法"] if aliases["刑法"] in law_names else None
    if penal_code:
        subjects = [f"{penal_code} {subject}"
                    if "刑罰" in subject and not _essay_resolve_law(subject, law_names, aliases)
                    else subject for subject in subjects]

    if not all(_essay_has_law_anchor(subject, law_names, aliases) for subject in subjects):
        return [query]
    return [query, *dict.fromkeys(subjects)]


def _merge_essay_laws(rankings, k, target_laws=()):
    if k <= 0:
        return []
    results = []
    seen = set()

    def add(law):
        identity = (law.get("law_name"), law.get("article_no"))
        if len(results) >= k or identity in seen:
            return False
        seen.add(identity)
        results.append(law)
        return True

    original = rankings[0] if rankings else []
    original_laws = {law.get("law_name") for law in original}
    primary_law = original[0].get("law_name") if original else None
    other_articles = {}
    # For an explicit secondary law, prefer its original hit before child-query backfill.
    for law in original:
        law_name = law.get("law_name")
        if law_name in target_laws and law_name != primary_law:
            articles = other_articles.setdefault(law_name, {})
            articles.setdefault((law_name, law.get("article_no")), law)
    for items in rankings[1:]:
        for law in items:
            law_name = law.get("law_name")
            identity = (law_name, law.get("article_no"))
            if (law_name != primary_law
                    and (law_name not in original_laws or law_name in target_laws)):
                articles = other_articles.setdefault(law_name, {})
                articles.setdefault(identity, law)

    # A lone off-target hit is retrieval noise; explicit split targets still reserve it.
    other_articles = {name: articles for name, articles in other_articles.items()
                      if name in target_laws or len(articles) >= 2}

    reserved = []
    remaining = k
    for law_name, articles in other_articles.items():
        slots = min(2, len(articles), remaining)
        if slots:
            reserved.append((law_name, list(articles.values()), slots))
            remaining -= slots
        if not remaining:
            break

    original_target = k - sum(slots for _, _, slots in reserved)
    for law in original:
        if len(results) >= original_target:
            break
        add(law)
    for law_name, articles, slots in reserved:
        present = sum(item.get("law_name") == law_name for item in results)
        for law in articles:
            if present >= slots:
                break
            if add(law):
                present += 1
    for law in original:
        add(law)
        if len(results) == k:
            return results
    for rank in range(max((len(items) for items in rankings[1:]), default=0)):
        for items in rankings[1:]:
            if rank < len(items):
                add(items[rank])
                if len(results) == k:
                    return results
    return results


def _search_essay_laws(query, k, law_options):
    law_names = _essay_law_names()
    aliases = _essay_law_aliases()
    queries = _essay_law_queries(query, law_names=law_names)
    target_laws = {_essay_resolve_law(item, law_names, aliases) for item in queries[1:]}
    target_laws.discard(None)
    rankings = [retriever.search_laws(
        item, k=k, min_vector_score=law_min_score, **law_options) for item in queries]
    found = rankings[0] if len(rankings) == 1 else _merge_essay_laws(rankings, k, target_laws)
    slots = _essay_ref_law_slots()
    if slots and len(found) == k > slots:
        found = _swap_in_reference_laws(query, found, slots, law_options, law_names, aliases, target_laws)
    extra = _essay_law_references(found, law_options)
    return found + extra if extra else found


def _essay_ref_law_slots():
    """How many of an essay's articles similar past answers may replace; 0 keeps plain search.

    3 by default: plain search found 12 of the 20 articles the evaluation essays must cite, this finds 19.
    """
    value = (os.environ.get("RAG_ESSAY_REF_LAWS") or "3").strip()
    return min(int(value), 4) if re.fullmatch(r"[0-9]{1,3}", value) else 0


def _tagged_articles(tag, law_names, aliases):
    """The articles a note's tag names (「刑訴法第131條之1」); none unless its law is exactly an indexed one, since
    「刑法施行法第3條」 is not 刑法第3條."""
    tag = normalize_text(tag).strip()
    match = ARTICLE_REFERENCE.search(tag)
    if not match:
        return []
    law = tag[:match.start()].strip(" 「」《》()")
    law = aliases.get(law, law)
    return cited_articles(law + tag[match.start():], law_names, aliases) if law in law_names else []


def _swap_in_reference_laws(query, found, slots, law_options, law_names, aliases, target_laws=()):
    """Give the last `slots` places to articles that model answers to similar questions were tagged with.

    A question rarely words an article the way the statute does, so searching the statutes alone missed 7 of the
    17 articles the eval essays must cite; with this 1 (the same question excluded from the notes: 4). The number
    of articles stays the same: more of them made drafts overflow the sheet.
    """
    if not hasattr(retriever, "search_refs") or not hasattr(retriever, "get_laws"):
        return found
    answers = [ref for ref in retriever.search_refs(query, k=24, **law_options)
               if ref.get("kind") == "essay_answer"][:5]
    votes = {}
    for rank, ref in enumerate(answers):
        for key in {key for tag in ref.get("laws") or [] if isinstance(tag, str)
                    for key in _tagged_articles(tag, law_names, aliases)}:
            votes[key] = votes.get(key, 0) + 1 / (2 + rank)
    def identity(law):
        return law.get("law_name"), law.get("article_no")

    head, tail = found[:-slots], found[-slots:]
    have = {identity(law) for law in found}
    # one passing tag in a loosely related note is not enough: the top note, or two of them, must cite it
    wanted = [key for key in sorted(votes, key=lambda key: (-votes[key], key)) if votes[key] >= 0.5 and key not in have]
    added = retriever.get_laws(wanted[:12])
    cited = set(cited_articles(query, law_names, aliases))
    picked = [law for law in tail if identity(law) in cited]
    # a law the question names keeps up to two articles: they often sit last, where the merge reserved them
    for name in {*target_laws, *(law for law in law_names if law in query),
                 *(law for alias, law in aliases.items() if alias in query)}:
        kept = sum(law.get("law_name") == name for law in head + picked)
        picked += [law for law in tail if law.get("law_name") == name and law not in picked][:max(0, 2 - kept)]
    ranked = sorted((law for law in [*tail, *added] if law not in picked and identity(law) in votes),
                    key=lambda law: -votes[identity(law)])
    unvoted = [law for law in tail if law not in picked and identity(law) not in votes]
    chosen = [*picked, *ranked, *unvoted][:slots]
    # articles that stay keep their order; new ones follow
    chosen.sort(key=lambda law: tail.index(law) if law in tail else len(tail))
    return [{**law, "rank": rank} for rank, law in enumerate(head + chosen, 1)]


def _planned_articles(query):
    """The indexed articles the model says this question needs; remembered, so a repeated search numbers them alike."""
    key, now = " ".join(query.split()).casefold(), time.monotonic()
    limit = _answer_limit()
    with _answer_lock:
        expires, planned = _article_plans.get(key, (0, ()))
        if expires > now:
            return planned
        # the hourly cap guards spending: once it is reached no answer follows, so a plan would be wasted
        if limit is not None and sum(ticket[0] > now - _ANSWER_CACHE_SECONDS for ticket in _answer_requests) >= limit:
            return ()
    names, aliases = _essay_law_names(), _essay_law_aliases()
    plan = plan_articles(query, names) if names else []
    planned = tuple(dict.fromkeys(
        key for law, article in plan or () for key in _tagged_articles(law + article, names, aliases)))[:8]
    with _answer_lock:
        if _article_plans.get(key, (0,))[0] > now:  # the same question, asked twice at once: both use one plan
            return _article_plans[key][1]
        # a plan stays until newer questions push it out; a failed call is retried after a while
        _article_plans[key] = (now + _ANSWER_CACHE_SECONDS if plan is None else float("inf"), planned)
        while len(_article_plans) > _ANSWER_CACHE_MAX:
            _article_plans.pop(next(iter(_article_plans)))
    return planned


def _merge_planned_laws(query, found, added, size, kept):
    """Fill `size` places: articles the question cites, then the model's picks, with places kept for what search found.

    `kept` is the part of the search results that holds on to its places: over three runs of the eval essays the
    picks alone gave 13-15 of the 17 articles they must cite, next to those from similar answers 16-17."""
    def identity(law):
        return law.get("law_name"), law.get("article_no")

    cited = set(cited_articles(query, _essay_law_names(), _essay_law_aliases()))
    searched = {identity(law) for law in found}
    share = size - 3
    ordered = [*(law for law in found[:size] if identity(law) in cited),
               *added[:share], *kept, *added[share:], *found[:size]]
    first = {}
    for law in ordered:
        first.setdefault(identity(law), law)
    merged = list(first.values())[:size]
    have = {identity(law) for law in merged}
    merged += [law for law in found[size:] if identity(law) not in have]  # articles the top hits refer to
    return [{**law, "rank": rank, **({} if identity(law) in searched else {"planned": True})}
            for rank, law in enumerate(merged, 1)]


def _add_planned_laws(question, query, found, laws=None):
    """RAG_PLAN: put the articles the model asked for next to those search found.

    An essay never gets more than its usual `laws` articles (more made drafts overflow the sheet); a `question` that
    gives the article itself, or only lists exam papers, needs no plan. `query` may carry words of an earlier turn."""
    results, law_results, elapsed_ms, warning = found
    if (not plan_enabled() or not law_k or not hasattr(retriever, "get_laws")
            or laws is None and (ARTICLE_REFERENCE.search(question) or _LISTING.search(question)
                                 or _requested_count(question))):
        return found
    planned = _planned_articles(query)
    if not planned:
        return found
    added = executor.submit(retriever.get_laws, planned).result()
    if not added:
        return found
    size = laws or 5
    # RAG_ESSAY_REF_LAWS put its articles last; without it the best search hits keep the places
    kept = law_results[size - 3:size] if laws and _essay_ref_law_slots() else law_results[:3]
    return results, _merge_planned_laws(query, law_results, added, size, kept), elapsed_ms, warning


def _essay_law_references(found, law_options, limit=4):
    """Articles a top hit applies (「第四十一條、第四十二條之規定…準用之」): the essay may only cite what <data> holds."""
    names, aliases = _essay_law_names(), _essay_law_aliases()
    have = {(law.get("law_name"), law.get("article_no")) for law in found}
    extra = []
    for law in found[:3]:
        source = law.get("law_name") or ""
        content = re.sub(r"本法|同法", "", law.get("content") or "")  # in a paragraph naming no other law: the source
        # a bare 「第41條」 in a paragraph (項) belongs to the source law. shortcut: a paragraph that names any
        # law (民事訴訟法第48條, 刑法第116條) is skipped whole, since cited_articles would carry that law over
        # to the bare numbers after it; resolve per-reference law scope if external articles are ever needed
        others = [name for name in (*names, *aliases) if name != source and name not in source]
        keys = [key for paragraph in content.split("\n")
                if not _NAMED_LAW.search(paragraph) and not any(name in paragraph for name in others)
                for key in cited_articles(f"{source}{paragraph}", names, aliases)]
        for key in keys:
            if key in have or len(extra) >= limit:
                continue
            hit = retriever.search_laws(f"{key[0]}{key[1]}", k=1, **law_options)
            if hit and (hit[0].get("law_name"), hit[0].get("article_no")) == key:
                extra.append({**hit[0], "rank": len(found) + len(extra) + 1})
                have.add(key)
    return extra


def _names_law(query):
    names, aliases = _essay_law_names(), _essay_law_aliases()
    return bool(cited_articles(query, names, aliases) or _NAMED_LAW.search(query)
                or any(alias in query for alias in aliases))


def _carry_law(query, earlier):
    """「那第 7 條呢？」 asks about the law the previous question named."""
    if not earlier or not ARTICLE_REFERENCE.search(query):
        return query
    # a law named in this question, even one the index lacks (公懲法第7條), is never replaced by an earlier one
    if _names_law(query):
        return query
    law = last_named_law(earlier, _essay_law_names(), _essay_law_aliases())
    return f"{law}{query}" if law else query


def _unprinted_articles(text):
    """(article, note) of cited articles still in force that the statute book already prints as deleted."""
    gone = {name: status for name, status in load_law_status().items() if status.get("missing")}
    names = {*_essay_law_names(), *(name.partition("第")[0] for name in gone)}
    cited = dict.fromkeys(law + article for law, article in cited_articles(text, names, law_aliases()))
    # the last known law stands in for one the index lacks (個資法施行細則第27條): the essay parser knows better
    read = {law + article for law, article in _essay_citations(text, names, law_aliases())}
    return [(name, gone[name]["note"]) for name in cited
            if name in gone and (name in read or name[name.index("第"):] in read)]


def _keyword_matched(results):
    """The questions the keywords found too: they score above anything vector search can give by itself."""
    floor = options.get("vector_weight", 1) / (options.get("rrf_k", 60) + 1)
    return [item for item in results if item.get("score", 0) > floor]


def _only_law(query):
    """(law, the query without its name) when the query names exactly one indexed law, else (None, query)."""
    names, aliases = _essay_law_names(), law_aliases()
    labels = {**{alias: name for alias, name in aliases.items() if name in names}, **{name: name for name in names}}
    unread, found = _NOT_A_NAMED_LAW.sub(lambda match: " " * len(match.group()), query), set()
    for label in sorted(labels, key=len, reverse=True):
        for match in re.finditer(re.escape(label) + "(?!施行)", unread):  # 警察法施行細則 is another law
            found.add(labels[label])
            start, end = match.span()
            unread, query = (text[:start] + " " * (end - start) + text[end:] for text in (unread, query))
    if len(found) != 1:
        return None, query
    return found.pop(), " ".join(re.sub(r"^\s*[之的]", "", query).split())


def _search_laws(query, k, law_options, law_name=None):
    """(articles, the law they were limited to). Naming a law drowned the rest of the question: every article of
    that law matches its name, the short ones best, so 警察職權行使法 查證身分之要件 missed 第6條. Search inside it instead.

    A named law may be mere background (警察觸犯刑法會停職嗎), so unless it was given separately or set apart, what plain
    search finds in other laws is interleaved, ahead when it put another law first; the law returned is then None.
    """
    named, rest = _only_law(query)
    if law_name:
        named, rest = law_name, rest if rest and named == law_name else query
    plain = []
    if not law_name:
        # 警察法第7條規定什麼 asks for one article, which plain search already puts first; 112年刑法的考題 asks for none
        topic = ARTICLE_REFERENCE.sub("", _drop_filters(_LISTING.sub(" ", _COUNT.sub(" ", rest))))
        content = re.sub(r"規定|內容|什麼|選擇題|申論題|[那呢嗎的是，。？?,\s]", "", topic)
        labels = "|".join(re.escape(label) for label in (named, *(
            alias for alias, name in law_aliases().items() if name == named)) if label)
        asked = named and len(content) > 1
        if not asked or not re.match(rf"\s*(?:{labels})\s", query):  # 「警職法 查證身分」 can only mean that law
            # a longer list when it will be merged: the named law fills the top of it
            plain = retriever.search_laws(query, k=max(k, 10) if asked else k, min_vector_score=law_min_score,
                                          **law_options)
            if not asked or not plain or re.search(rf"(?:觸犯|違反|涉犯)\s*(?:{labels})", query):
                return plain[:k], None
    # 第6條 alone means that article of the law given separately
    cited = [pair for pair in cited_articles(f"{law_name or ''} {query}", _essay_law_names(), law_aliases())
             if pair[0] == named]
    found = {}
    for law in (*retriever.get_laws(cited), *retriever.search_laws(rest, k=k, law_name=named, **law_options)):
        found.setdefault(law["article_no"], law)
    inside = list(found.values())[:k]
    if not plain:
        return inside, named
    pairs = zip_longest(inside, [law for law in plain if law["law_name"] != named])
    if plain[0]["law_name"] != named:
        pairs = zip_longest(plain, inside)
    both = [law for pair in pairs for law in pair if law]
    return list({(law["law_name"], law["article_no"]): law for law in both}.values())[:k], None


def _search_data(query, laws=None, *, choice_only=False, seed=None):
    started = time.perf_counter()
    years = _exam_years(query)
    categories = _exam_categories(query)
    # an essay's own text ("某次測驗共有30題") is not a request for more questions
    requested = _requested_count(query) if laws is None else None
    k = wanted = min(requested or 5, MAX_QUESTIONS)
    if seed is not None:
        k = max(_QUIZ_POOL, wanted)
    # the filters and k carry the year, track and count; left in the text, "112年"/"行政警察"/"20題"
    # only blur keyword matching, and "列出…的考題" keeps the law name from matching as a phrase at all
    plain = _LISTING.sub(" ", _COUNT.sub(" ", query) if requested else query).strip() or query
    if choice_only:
        plain = _quiz_topic(query)
        if not plain:
            return [], [], (time.perf_counter() - started) * 1000, _QUIZ_NO_TOPIC
    text = plain
    topic = ""
    if years or categories:
        # A pure listing query ("112年行政警察的考題", "那113年呢？") is nothing but filters: keep
        # the track words and drop only the year, or keyword/vector matching has nothing left at all.
        topic = _drop_filters(plain, bool(categories))
        text = topic or _drop_filters(plain, False) or plain
    def make_search_options(**filters):
        search_options = dict(options, **filters)
        if choice_only:
            search_options["question_types"] = {"choice"}
        return search_options

    search_options = make_search_options(years=years or None, categories=categories or None)
    results = retriever.search(text, k=k, mode=mode, **search_options)
    warning = ""
    if categories and not results:
        named = _named_categories(query)
        year_note = f"{'、'.join(map(str, sorted(years)))}年" if years else ""
        if years:
            # keep the year, drop the track: that track may simply have run no exam that year
            results = retriever.search(text, k=k, mode=mode, **make_search_options(years=years))
            if results:
                warning = f"{_NO_YEAR}{year_note}{named}的相關題目，以下為同年度其他類科的考題。\n\n"
                categories = set()  # dropped, so the paper cited first below must not ask for it either
        if not results and years:
            # then the track in other years, before giving up both
            results = retriever.search(text, k=k, mode=mode, **make_search_options(categories=categories))
            if results:
                warning = f"{_NO_YEAR}{year_note}{named}的相關題目，以下為{named}其他年度的考題。\n\n"
                years = set()
        if not results:
            results = retriever.search(plain, k=k, mode=mode, **make_search_options())
            warning = (f"{_NO_YEAR}{year_note}{named}的相關題目，以下為不限年度與類科的考題。\n\n"
                       if years else f"{_NO_YEAR}{named}的相關題目，以下為其他類科的考題。\n\n")
    elif years and not results:
        results = retriever.search(plain, k=k, mode=mode, **make_search_options())
        if results:
            warning = f"{_NO_YEAR}{'、'.join(map(str, sorted(years)))}年的相關題目，以下為其他年份的考題。\n\n"
    if choice_only:
        results = [item for item in results if item.get("type") == "choice"]
        if seed is not None:
            # Beyond the first few, vector search alone drifts to other subjects and English cloze questions: draw
            # only from questions the keywords found too.
            pool = _keyword_matched(results)
            if mode == "hybrid" and len(pool) > wanted:
                results = random.Random(seed).sample(pool, wanted)
        results = results[:wanted]
    if years or categories:
        # show the paper that matched first: a shared paper lists up to 30 tracks
        def matches(appearance):
            return ((not years or appearance.get("year") in years)
                    and (not categories or appearance.get("category") in categories))
        results = [{**item, "appears_in": sorted(item["appears_in"], key=lambda a: not matches(a))}
                   if isinstance(item.get("appears_in"), list) else item for item in results]
    if (years or categories) and not topic and not warning:
        # Only filters were asked for, so every match is relevant; a weak text score is not a warning.
        results = [{**item, "low_confidence": False} if item.get("low_confidence") else item
                   for item in results]
    if requested and requested > MAX_QUESTIONS and len(results) == MAX_QUESTIONS:
        warning += f"{_TOO_MANY}，以下為最相關的題目。\n\n"
    law_results = []
    if law_k and hasattr(retriever, "search_laws"):
        law_options = {key: options[key] for key in (
            "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations"
        ) if key in options}
        if laws is not None:
            law_results = _search_essay_laws(query, laws or law_k, law_options)
        else:
            law_results = _search_laws(query, law_k, law_options)[0]
    elapsed_ms = (time.perf_counter() - started) * 1000
    meta = getattr(retriever, "meta", None)
    if any(item.get("low_confidence") for item in results):
        warning += LOW_CONFIDENCE_NOTICE + "\n\n"
    if (mode != "keyword" and meta is not None
            and embedding_text_version(meta) == LEGACY_EMBEDDING_TEXT_VERSION):
        warning += LEGACY_INDEX_WARNING + "\n\n"
    warning += "".join(f"{_LAW_STATUS}{name}：{note}\n\n" for name, note in _unprinted_articles(query))
    return results, law_results, elapsed_ms, warning


def _search_reference_data(query):
    if not hasattr(retriever, "search_refs"):
        return []
    ref_options = {key: options[key] for key in (
        "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations"
    ) if key in options}
    return retriever.search_refs(query, k=3, **ref_options)


def _search_refs(query):
    return executor.submit(_search_reference_data, query).result()


def _search_output(results, law_results, elapsed_ms, warning, refs=()):
    return (f"{warning}查詢耗時：{elapsed_ms:.0f} 毫秒\n\n"
            f"{render(results, include_notice=False, laws=law_results, refs=refs)}")


def run_search(query):
    if not query or not query.strip():
        return "請輸入問題。"
    if len(query) > 2000:
        return "問題請勿超過 2,000 字。"
    results, law_results, elapsed_ms, warning = _search_data(query)
    return _search_output(
        results, law_results, elapsed_ms, warning, _search_reference_data(query)
    )


def _law_identities(laws):
    return [(law.get("law_name"), law.get("article_no")) for law in laws or []]


def _store_answer(key, result, laws=()):
    with _answer_lock:
        _answer_cache.pop(key, None)
        _answer_cache[key] = (time.monotonic() + _ANSWER_CACHE_SECONDS, dict(result), _law_identities(laws))
        while len(_answer_cache) > _ANSWER_CACHE_MAX:
            _answer_cache.pop(next(iter(_answer_cache)))


def _cached_chat_answer(query, results, laws, history=(), *, use_cache=True, generate=None, refs=()):
    if generate is None:
        if refs:
            generate_answer = lambda q, found, found_laws, history=(): generate_chat_answer(
                q, found, found_laws, history=history, refs=refs)
        else:
            generate_answer = generate_chat_answer
    else:
        generate_answer = generate
    now = time.monotonic()
    key = " ".join(query.split()).casefold()
    if not chat_enabled():
        return generate_answer(query, results, laws, history=history)

    if use_cache:
        with _answer_lock:
            cached = _answer_cache.get(key)
            # a plan that failed then and works now changes the articles, and [條n] would name another one
            if cached and cached[0] > now and cached[2] == _law_identities(laws):
                return dict(cached[1])
            _answer_cache.pop(key, None)

    limit = _answer_limit()
    ticket = (now, object())
    with _answer_lock:
        cutoff = now - _ANSWER_CACHE_SECONDS
        while _answer_requests and _answer_requests[0][0] <= cutoff:
            _answer_requests.popleft()
        if limit is not None:
            if len(_answer_requests) >= limit:
                return {"status": "limited", "citations": [], "invalid_citations": [],
                        "reason": "AI 回答已達本小時上限"}
            _answer_requests.append(ticket)

    try:
        result = generate_answer(query, results, laws, history=history)
    except Exception as exc:
        # Keep the chat usable and the quota slot refunded; the message may hold user text, so log the type only.
        print(f"chat answer failed: {type(exc).__name__}", file=sys.stderr)
        result = {"status": "error", "reason": "內部錯誤"}
    if result.get("status") == "ok":
        if use_cache:
            _store_answer(key, result, laws)
    else:
        with _answer_lock:
            try:
                _answer_requests.remove(ticket)
            except ValueError:
                pass
    return result


def _history_text(history):
    messages = []
    for item in history or []:
        if isinstance(item, dict):
            role, content = item.get("role"), item.get("content")
            metadata = item.get("metadata")
        else:
            role, content = getattr(item, "role", None), getattr(item, "content", None)
            metadata = getattr(item, "metadata", None)
        if isinstance(metadata, dict) and metadata.get("title"):
            continue
        if role in ("user", "assistant") and isinstance(content, str):
            messages.append({"role": role, "content": content})
    return messages


def _low_confidence_without_laws(results, laws, refs=()):
    return (not laws and not refs
            and (not results or any(item.get("low_confidence") for item in results)))


def _safe_model_text(value):
    return escape(MARKDOWN_LINK.sub(_unlink, str(value or "")))


def _revision_key():
    configured = (os.environ.get("RAG_ESSAY_REVISION_KEY") or "").strip()
    return configured.encode("utf-8") if configured else _REVISION_KEY


def _essay_token(answer_id):
    if not isinstance(answer_id, str) or not _ANSWER_ID.fullmatch(answer_id):
        return None
    tag = hmac.new(_revision_key(), answer_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"{answer_id}.{tag}"


def _essay_exam_history(results):
    appearances = {}
    for result in results or []:
        if not isinstance(result, dict) or result.get("low_confidence"):
            continue
        for citation in result.get("citations") or []:
            if not isinstance(citation, dict) or citation.get("year") is None:
                continue
            year = " ".join(str(citation["year"]).split())
            track = citation.get("category") or citation.get("subject")
            track = " ".join(str(track).split()) if track else ""
            # one exam catalogued under an old and a new track name counts once (shortest name shown)
            aliases = _CATEGORY_ALIASES.get(track, ())
            if len(aliases) == 2:
                track = min(aliases, key=lambda name: (len(name), name))  # sets have no fixed order
            # one paper is often shared by many tracks: count years, list the tracks per year
            tracks = appearances.setdefault(year, set())
            if track:
                tracks.add(track)
    if not appearances:
        return ""
    ordered = sorted(appearances, key=lambda year: (0, int(year)) if year.isdigit() else (1, year))
    labels = []
    for year in ordered[:5]:
        tracks = sorted(appearances[year])
        label = f"{_safe_model_text(year)} 年"
        if tracks:
            more = f"等 {len(tracks)} 類科" if len(tracks) > 1 else ""
            label += f"（{_safe_model_text(tracks[0])}{more}）"
        labels.append(label)
    summary = "、".join(labels) + ("…" if len(ordered) > 5 else "")
    return f"相近考題：{summary}，共 {len(ordered)} 個年度"


def _essay_answer_id(conversation):
    """answerId from the last assistant message's 擬答編號 line, or None when missing or tampered."""
    for item in reversed(conversation):
        if item["role"] != "assistant":
            continue
        found = _ESSAY_TOKEN.search(item["content"])
        if not found:
            return None
        answer_id, _, tag = found.group(1).rpartition(".")
        if not _ANSWER_ID.fullmatch(answer_id):
            return None
        expected = _essay_token(answer_id).rsplit(".", 1)[-1]
        return answer_id if hmac.compare_digest(tag, expected) else None
    return None


def _essay_revision_id(message, conversation, quiz_answered):
    """answerId when the message is a follow-up edit of the previous essay answer sheet."""
    if quiz_answered or _ESSAY_PREFIX.match(message) or _ESSAY_GRADING.search(message):
        return None
    message = str(message or "").strip()
    if (message.endswith(("？", "?")) or _ESSAY_QUESTION.search(message)
            or _SOURCE_REFERENCE.search(message)):
        return None
    explicit = _ESSAY_REVISION_POINTER.search(message) and _ESSAY_REVISION_VERB.search(message)
    if not explicit and not (len(message) <= 15 and _ESSAY_REVISION_SIMPLE.fullmatch(message)):
        return None
    return _essay_answer_id(conversation)


# Names an essay uses that the index or its abbreviation list lacks. The value is the full name; a law the index does
# not have still needs its entry, or 國民法官法 would be read as 民法 and 移民法 too.
_CITED_LAWS = {
    "憲法": "中華民國憲法", "憲法增修條文": "中華民國憲法增修條文", "增修條文": "中華民國憲法增修條文",
    "兩岸條例": "臺灣地區與大陸地區人民關係條例", "兩岸人民關係條例": "臺灣地區與大陸地區人民關係條例",
    "兩岸關係條例": "臺灣地區與大陸地區人民關係條例", "處罰條例": "道路交通管理處罰條例",
    "UNCLOS": "聯合國海洋法公約", "海洋法公約": "聯合國海洋法公約", "移民法": "入出國及移民法", "通訊保障監察法": "通訊保障及監察法",
    **{name: name for name in ("國民法官法", "陸海空軍刑法", "刑事補償法", "軍事審判法", "兒童及少年性剝削防制條例")},
}
_TREATY = (r"(?:聯合國|國際|日內瓦|海洋法|難民地位|公民與|公民及|政治權利|經濟社會|兒童權利|身心障礙者權利|消除)[一-鿿]*?"
           r"(?:公約|憲章|議定書|協定)|公約|UNCLOS")
# 憲法法庭, 合憲法律 and the like do not name the constitution
_NOT_A_LAW_NAME = r"(?!法庭|法院|法官|法律|法規|法制|解釋|判決|保障|上之?|層次)"
# the words right before 第N條 when they name a law, listed or not
_LAW_LABEL = re.compile(r"[一-鿿]*(?:法|條例|規則|辦法|細則|標準|通則|規程|準則|要點)(?=[」》〉)]*\s*$)")
# 同法, 該條例: the law named before; 依法, 合法 and a bare 條例 name none
_LAW_PRONOUN = re.compile(r"(?:^|.*(?:同|本|該|前揭|前開|上開|上述|此|新|舊|現行|修正前|修正後))(?:法|條例|規則|辦法|細則|標準)$"
                          r"|.*(?:依|合|違|不|無|司|立|執|修|方|適|非)法$")
_LAW_LEAD_IN = re.compile(r"依據|依照|依|按|違反|適用|參照|參|以及|及(?!其)|與|和|或|(?<!因)應|(?<!關)係|屬|牴觸|符合|不符|落實|貫徹|侵害|"
                          r"涉犯|涉及|構成|觸犯|論以|逕以|根據|基於|公布|施行(?!細則|法)|因(?!應)|受(?!刑)|就|另|並|惟|即|為|(?<!施)以")


def _essay_citations(text, law_names, aliases):
    """(law, article) for every 第N條 an essay cites. The law carries over (「同法第7條」「、第8條」); one the index
    lacks keeps the essay's own wording, so its number is never looked up in another law."""
    text = normalize_text(text)
    known = {**{name: name for name in law_names}, **aliases, **{law: law for law in aliases.values()}, **_CITED_LAWS}
    # leftmost, longest name first: 監察法 is not found inside 通訊保障監察法
    names = re.compile(_TREATY + "|(?:" + "|".join(map(re.escape, sorted(known, key=len, reverse=True))) + ")"
                       + _NOT_A_LAW_NAME)
    cited, law, treaty, end = [], "", "", 0
    for match in ARTICLE_REFERENCE.finditer(text):
        before, end = text[end:match.start()], match.end()
        found = [name for name in names.finditer(before) if not _LAW_PRONOUN.fullmatch(name.group())]
        label = _LAW_LABEL.search(before)
        unlisted = label and not (found and found[-1].end() == label.end()) and _LAW_LEAD_IN.split(label.group())[-1]
        if unlisted and not _LAW_PRONOUN.fullmatch(unlisted) and not _LAW_PRONOUN.fullmatch(label.group()):
            law = unlisted
        elif found:
            name = found[-1].group()
            law = (treaty or name) if name == "公約" else known.get(name, name)
            if re.search(_TREATY, law):
                treaty = law
        # cited_articles reads the number (Chinese numerals, 之1) once the law is known
        article = cited_articles("x" + match.group(), ("x",), {})[0][1]
        cited.append((law, article))
    return list(dict.fromkeys(cited))


def _essay_article_notes(essay, laws):
    """Split the articles an essay cites without having been given them: those the index has (with their text,
    for the reader to compare) and those it does not. Runs on the executor thread."""
    text = "\n".join([str(essay.get("title") or ""), *(
        str(section.get(key) or "") for section in essay.get("sections") or [] for key in ("heading", "text"))])
    given = {(law.get("law_name"), law.get("article_no")) for law in laws}
    cited = _essay_citations(text, _essay_law_names(), _essay_law_aliases())
    status = load_law_status()
    # what the reader must know about a cited article besides its text: not in force yet, or partly struck down
    essay["law_status"] = [f"{law}{article}：{status[law + article]['note']}" for law, article in dict.fromkeys(cited)
                           if law + article in status and ((law, article) in given or status[law + article].get("missing"))]
    missing = [(law, article) for law, article in cited
               if (law, article) not in given and (law or article not in {number for _, number in given})]
    found = retriever.get_laws([key for key in missing if key[0]])
    known = {(law["law_name"], law["article_no"]) for law in found}
    unknown = [f"{law}{article}" for law, article in missing
               if (law, article) not in known and not status.get(law + article, {}).get("missing")]
    # 尚難逕論漁業法第5條 beside 漁業法第5條: the same citation with the sentence before it still attached
    return found, [name for name in unknown if not any(name != other and name.endswith(other) for other in unknown)]


def _essay_reply(essay, results=()):
    parts = []
    exam_history = _essay_exam_history(results)
    if exam_history:
        parts.append(exam_history)
    changed = essay.get("changed") or []
    if changed:
        parts.append("已修改：" + "、".join(_safe_model_text(label) for label in changed))
    parts.append(f"📝 **申論擬答：{_safe_model_text(essay.get('title'))}**")
    for section in essay.get("sections") or []:
        heading = _safe_model_text(section.get("heading"))
        if heading:
            parts.append(f"**{heading}**")
        # each numbered item is its own line on the answer sheet: keep the breaks, and keep "1." literal
        parts.append(re.sub(r"(?m)^(\d+)([.)])", r"\1\\\2", _safe_model_text(section.get("text")))
                     .replace("\n", "\n\n"))
    layout = essay.get("layout")
    if layout:
        detail = (f"📄 答題紙版面：共 {layout['totalLines']} 行、{layout['pagesUsed']} 頁，"
                  f"尚餘 {layout['remainingLines']} 行。")
        labels = {"pdf": "下載 PDF", "docx": "下載 Word"}
        urls = {}
        for file in essay.get("files") or []:
            if not isinstance(file, dict) or file.get("format") not in labels:
                continue
            url = _public_essay_url(file.get("url"), file["format"])
            url = quote(str(url or ""), safe=":/?#@!$&*+,;=%-._~")
            if _valid_http_url(url):
                urls.setdefault(file["format"], url)
        links = [f"[{labels[format_name]}]({urls[format_name]})"
                 for format_name in ("pdf", "docx") if format_name in urls]
        if links:
            detail += "　" + "　".join(links) + "　（連結 24 小時內有效）"
        parts.append(detail)
    if essay.get("note"):
        parts.append(str(essay["note"]))
    parts.append("⚠️ 擬答由 AI 撰寫，未逐句查證，請對照下方來源；不保證得分。")
    if essay.get("law_status"):
        parts.append("引用的條文請注意：")
        parts.extend(f"- {escape(note)}" for note in essay["law_status"])
    found, unverified = essay.get("article_notes") or ([], essay.get("unverified_articles") or [])
    if found:
        parts.append("下列條文是 AI 自行引用，撰寫時沒有看到原文，請對照：")
        for law in found[:6]:
            url = law.get("url")
            link = (f"　[全國法規資料庫]({quote(url, safe=':/?&=%#-._~+;,')})" if is_official_law_url(url) else "")
            note = f"（{law['status_note']}）" if law.get("status_note") else ""
            content = re.sub(r"\s*\n\s*", " ", truncate_law_content(law.get("content"), 120)).strip()
            parts.append(f"- {escape(law['law_name'] + law['article_no'])}：{escape(content + note)}{link}")
        if len(found) > 6:
            parts.append("另有：" + "、".join(escape(law["law_name"] + law["article_no"]) for law in found[6:]) + "。")
    if unverified:
        parts.append(("下列條號查不到原文（法規名稱或條號可能有誤，或是本站未收錄），請自行核對："
                      if essay.get("article_notes") else "下列條號不在本次檢索到的條文中，請自行核對：")
                     + "、".join(_safe_model_text(article) for article in unverified[:10]) + "。")
    unverified_judgments = essay.get("unverified_judgments") or []
    if unverified_judgments:
        parts.append("下列裁判字號未出現在本次檢索到的裁判資料中，請自行核對：" + "、".join(
            _safe_model_text(citation) for citation in unverified_judgments
        ) + "。")
    answer_id = essay.get("answer_id")
    token = _essay_token(answer_id)
    if token:
        parts.append(f"擬答編號：{token}")
    return "\n\n".join(parts)


def _chat_sources(results, laws, web=(), judgments=(), hide_answers=False, refs=()):
    if not results and not laws and not web and not judgments and not refs:
        return None
    title = f"檢索到的考題與條文（{len(results)} 題、{len(laws)} 條"
    if web:
        title += f"、網路 {len(web)} 筆"
    if judgments:
        title += f"、裁判 {len(judgments)} 筆"
    if refs:
        title += f"、參考資料 {len(refs)} 筆"
    title += "）"
    pieces = []
    questions = _render_questions(results, include_notice=False, include_numbers=True,
                                  hide_answers=hide_answers, include_ids=True)
    if results:
        pieces.append(("答案已隱藏，作答後再問我對答案。  \n" if hide_answers else "") + questions)
    statutes = render_laws(laws, include_numbers=True)
    if statutes:
        pieces.append(statutes)
    references = render_references(refs)
    if references:
        pieces.append(references)
    if web:
        lines = ["## 網路搜尋結果（非官方來源）"]
        for index, item in enumerate(web, 1):
            safe_url = quote(str(item.get("url") or ""), safe=":/?&=%#-._~+;,")
            web_title = _safe_model_text(item.get("title"))
            date = _safe_model_text(item.get("date")).strip()
            snippet = _safe_model_text(item.get("snippet"))
            if date:
                web_title += f"（{date}）"
            # Labels keep untrusted text from starting a line as "## " or "[條n]" (would break/spoof source pop-ups).
            lines.extend(["", f"[網{index}]", "",
                          f"標題：{web_title}", "", f"摘要：{snippet}", "",
                          f"[開啟來源網頁]({safe_url})"])
        pieces.append("  \n".join(lines))
    if judgments:
        lines = ["## 實務見解（法院裁判摘錄）"]
        for index, item in enumerate(judgments, 1):
            judgment_title = _safe_model_text(item.get("title"))
            court = _safe_model_text(item.get("court")).strip()
            date = _safe_model_text(item.get("date")).strip()
            excerpt = _safe_model_text(item.get("excerpt"))
            details = "，".join(value for value in (court, date) if value)
            if details:
                judgment_title += f"（{details}）"
            safe_url = quote(str(item.get("url") or ""), safe=":/?&=%#-._~+;,")
            lines.extend(["", f"[判{index}]", "",
                          f"字號：{judgment_title}", "",
                          f"摘錄：{excerpt}", "",
                          f"[開啟裁判全文]({safe_url})"])
        pieces.append("  \n".join(lines))
    return {"role": "assistant", "content": "\n\n".join(pieces),
            "metadata": {"title": title}}


def _is_follow_up(question):
    # an article lookup (那第7條呢) is handled by _carry_law
    if ARTICLE_REFERENCE.search(question):
        return False
    if _FOLLOW_UP.search(question):
        return True
    # a short question with no law of its own (誰來裁處？); a bare topic (比例原則) is a new question
    return (len(re.sub(r"[\s\W_]+", "", question)) <= 6 and re.search(r"[嗎呢?？]\s*$", question)
            and not _LAW_WORD.search(question)
            and not any(alias in question for alias in _essay_law_aliases()))


def _topic(questions):
    """The previous question, reaching back past follow-ups (那如果我拒絕呢 → 為什麼？)."""
    picked = []
    for question in reversed(questions[-5:]):
        picked.insert(0, question)
        # 那第7條呢 borrowed its law from the question before it
        borrowed = ARTICLE_REFERENCE.search(question) and not _names_law(question)
        if not (_is_follow_up(question) or borrowed):
            break
    if not any(_COMPARE.search(question) for question in picked):
        # 112年行政警察 → 那外事警察呢 → 那113年呢: each later year or track replaces the earlier one
        year_seen = track_seen = False
        for index in reversed(range(len(picked))):
            original = picked[index]
            if year_seen:
                picked[index] = _EXAM_YEARS.sub("", picked[index])
            if track_seen:
                picked[index] = _CATEGORY_PATTERN.sub(" ", picked[index])
            year_seen = year_seen or bool(_exam_years(original))
            track_seen = track_seen or bool(_CATEGORY_PATTERN.search(original))
    return " ".join(picked) or None


def _search_turn(question, earlier=None, laws=None, context=None, *, choice_only=False, seed=None):
    def run(query):
        kwargs = {"choice_only": True} if choice_only else {}
        if seed is not None:
            kwargs["seed"] = seed
        return executor.submit(_search_data, query, laws, **kwargs).result()

    def planned(query, found):
        return _add_planned_laws(question, query, found, laws)

    if earlier and _exam_years(question) and not _COMPARE.search(question):
        earlier = _EXAM_YEARS.sub("", earlier)  # "那113年呢？" replaces the year, not adds to it
    # "那外事警察呢？" has no 考題 of its own; the earlier question says it is about exam papers
    if (earlier and _CATEGORY_PATTERN.search(question) and _exam_categories(f"{question} {earlier}")
            and not _COMPARE.search(question)):
        earlier = _CATEGORY_PATTERN.sub(" ", earlier)  # "那外事警察呢？" replaces the track too
    if choice_only:
        topic = _quiz_topic(question)
        # 「再考我5題刑法」「那換刑法出5題」 name their own subject; only a bare 再出3題 or 再出3題112年的 reuses the last one
        if topic and (_drop_filters(topic) or not (earlier and _is_follow_up(question))):
            return run(_carry_law(question, context or earlier))
        return run(f"{earlier} {question}" if earlier else question)
    if earlier and _is_follow_up(question):
        return planned(f"{earlier} {question}", run(f"{earlier} {question}"))
    query = _carry_law(question, context or earlier)
    found = run(query)
    if earlier and _low_confidence_without_laws(*found[:2]):
        retry = run(f"{earlier} {question}")
        if not _low_confidence_without_laws(*retry[:2]):
            return planned(f"{earlier} {question}", retry)
    return planned(query, found)


def _quiz_topic(question):
    """What a quiz request is about ("出5題刑事訴訟法的選擇題考我" → 刑事訴訟法); "" when it names nothing."""
    text = _QUIZ_START.sub(" ", _QUIZ_USING.sub(r"\1 ", question))
    text = _COUNT.sub(" ", _QUIZ_VERB.sub(" ", text))
    text = _QUIZ.sub(" ", _LISTING.sub(" ", _QUIZ_KIND.sub(" ", _QUIZ_LOOSE_COUNT.sub(" ", text))))
    pieces = []
    for piece in re.split(r"[\s，。！？,!?；;]+", text):
        piece = _QUIZ_TAIL.sub("", _QUIZ_LEAD.sub("", piece.strip("、.：:「」『』")))
        piece = _QUIZ_ABOUT.sub("", _QUIZ_SWITCH.sub("", piece))
        if piece and not _QUIZ_FILLER.fullmatch(piece):
            pieces.append(piece)
    return " ".join(pieces)


def _quiz_context(questions):
    """Earlier turns a quiz request may lean on: an answer line (1.A 2.B) or a retry's ids name no topic, and
    「再出3題」 after grading searched "1.A 2.B" and returned English questions."""
    kept, quizzed = [], False
    for question in questions:
        # 「第3題為什麼是B」 is about the quiz: its words made 「再出3題」 search for them instead of the topic
        if (_parse_quiz_answers(question) is None and not question.startswith(_RETRY_PREFIX)
                and not (quizzed and _quiz_item(question))):
            kept.append(question)
        quizzed = quizzed or bool(_QUIZ.search(question)) or question.startswith(_RETRY_PREFIX)
    return kept


def _quiz_item(message):
    """The match when a message briefly asks about one question of a quiz; a longer text is a new question that
    happens to be numbered, and 「第3題那種再出3題」 asks for new ones."""
    match = _QUIZ_ITEM.match(message)
    if not match or len(message) > 60 or len(_QUIZ_ITEM_NUMBER.findall(message)) != 1:
        return None
    # 這一題 and 上一題 point at a question; they do not ask for one more
    rest = re.sub(r"[這那哪上下前後同]\s*[一1]\s*題", "", message[match.end():])
    return None if _requested_count(rest) else match


def _parse_quiz_answers(text):
    """Return numbered A-D answers, or None when the whole message is not an answer."""
    text = unicodedata.normalize("NFKC", text).strip().upper()
    if re.fullmatch(r"[A-D](?:\s*[A-D])*", text):
        return {index: value for index, value in enumerate(re.findall(r"[A-D]", text), 1)}
    matches = list(re.finditer(r"(\d+)\s*[.:\-]?\s*([A-D])", text))
    if not matches:
        return None
    cursor = 0
    answers = {}
    for match in matches:
        separator = text[cursor:match.start()]
        if separator and not re.fullmatch(r"[\s,;、]+", separator):
            return None
        number = int(match.group(1))
        if number in answers:
            return None
        answers[number] = match.group(2)
        cursor = match.end()
    return answers if not text[cursor:].strip() else None


def _parse_retry_ids(text):
    """Parse an exact-ID quiz request; return None for ordinary messages."""
    if not text.startswith(_RETRY_PREFIX):
        return None
    raw = text[len(_RETRY_PREFIX):].strip()
    identifiers = [part.strip() for part in raw.split(",")]
    if not raw or len(identifiers) > MAX_QUESTIONS or any(not _QUESTION_ID.fullmatch(item) for item in identifiers):
        return None
    return list(dict.fromkeys(identifiers))


def _last_quiz(questions, conversation, grading=False):
    """(results, missing ids, retry ids) of the quiz last given, skipping only answers to it and questions about it."""
    for index in reversed(range(len(questions))):
        question = questions[index]
        retry = _parse_retry_ids(question)
        if retry is not None:
            results = executor.submit(retriever.get_by_ids, retry, question_types={"choice"}).result()
            found = {item.get("question_id") for item in results}
            return results, [identifier for identifier in retry if identifier not in found], retry
        # an answer line still belongs to the quiz after 「第2題和第4題差在哪」, though that one was searched normally
        if _quiz_item(question) or (grading and _QUIZ_ITEM.match(question) and not _QUIZ.search(question)):
            continue
        if _QUIZ.search(question):
            prior = _quiz_context(questions[:index])
            shown = next((item["content"] for item in reversed(conversation) if item["role"] == "assistant"
                          and "請回覆答案，例如：" in item["content"]), "")
            seed = _QUIZ_SEED.search(shown)  # none: a quiz given before quizzes were drawn at random
            results, _, _, _ = _search_turn(question, executor.submit(_topic, prior).result(),
                                            context="\n".join(prior[-3:]), choice_only=True,
                                            seed=seed and seed.group(1))
            return results, [], None
        if _parse_quiz_answers(question) is None:
            return None
    return None


def _quiz_number(match):
    value = unicodedata.normalize("NFKC", match.group(1) or match.group(2))
    if value.isdigit():
        return int(value)
    tens, ten, ones = value.rpartition("十")
    digit = "零一二三四五六七八九".find
    return (digit(tens) if tens else 1) * 10 + (digit(ones) if ones else 0) if ten else digit(ones)


def _quiz_laws(items):
    """The statutes the index links to these questions, the ones a question names itself first."""
    linked = [sorted(item.get("articles") or [], key=lambda row: row.get("method") != "explicit")[:3] for item in items]
    wanted = list(dict.fromkeys((row["law_name"], row["article_no"]) for rows in linked for row in rows))
    return executor.submit(retriever.get_laws, wanted).result() if wanted else []


def _explain_quiz(items, heading=""):
    """AI explanation of quiz questions [(number, item, request)]; "" when there is none to show."""
    query = "\n".join(request for _, _, request in items)
    query += "\n請以原測驗題號標示每題解析，使用「第 n 題」文字，不要使用 [題n] 引用。"
    numbers, data = [number for number, _, _ in items], []
    for number, item, _ in items:
        passage = " ".join(str(item.get("passage") or "").split())
        stem = " ".join(str(item.get("stem") or "").split())
        data.append({**item, "low_confidence": False,
                     "stem": f"原測驗第 {number} 題；" + (f"題組文章：{passage}；" if passage else "") + stem})
    try:
        laws = _quiz_laws([item for _, item, _ in items])
        if laws:
            query += ("\n檢索條文是現行條文，與該題有關才引用並標 [條n]；"
                      "若現行條文與考選部答案不合，請說明考試後可能已經修法，不要硬湊。")
        result = _cached_chat_answer(query, data, laws, history=(), use_cache=False)
    except Exception as exc:
        print(f"quiz explanation failed: {type(exc).__name__}", file=sys.stderr)
        return ""
    if result.get("status") == "limited":
        return "AI 回答已達本小時上限，這次沒有解析。"
    if result.get("status") != "ok":
        return ""

    def _article(match):
        # numbers would point at a list this reply does not show, so name the article instead
        index = int(match.group(1))
        if not 0 < index <= len(laws):
            return ""
        label = laws[index - 1]["law_name"] + laws[index - 1]["article_no"]
        line = match.string[match.string.rfind("\n", 0, match.start()) + 1:match.start()]
        return "" if label in re.sub(r"\s", "", line) else f"（{label}）"

    # the model is told to write "第 n 題"; a [題n] citation closing a line repeats it, so drop that one
    grounded = re.sub(r"[ \t]*\[題\s*\d+\](?=[ \t]*(?:\n|$))", "", str(result.get("grounded") or ""))
    grounded = re.sub(
        r"\[題\s*(\d+)\]",
        lambda match: f"第 {numbers[int(match.group(1)) - 1] if 0 < int(match.group(1)) <= len(numbers) else int(match.group(1))} 題",
        grounded)
    grounded = re.sub(r"\[條\s*(\d+)\]", _article, grounded)
    grounded, supplement = (re.sub(r"(?<!\n)\n(?!\n)", "\n\n", _safe_model_text(part).strip())
                            for part in (grounded, result.get("supplement")))
    parts = [grounded] if grounded else []
    if supplement:
        # uncited reasons were generated, paid for and then dropped, leaving only "正確答案是 D"
        parts.append("⚠️ 以下是 AI 依自身知識的說明，未經查證；條號、數字請自行核對。\n\n" + supplement)
    notes = [f"{law['law_name']}{law['article_no']}：{law['status_note']}" for law in laws
             if law.get("status_note") and law["law_name"] + law["article_no"] in re.sub(r"\s", "", "".join(parts))]
    if parts and notes:
        parts.append("注意：" + "\n\n".join(escape(note) for note in notes))
    return heading + "\n\n".join(parts) if parts else ""


# 國民法官, 人民法院, 難民法, 警察法規 and 罪刑法定 are not 民法, 警察法 or 刑法
_NOT_A_NAMED_LAW = re.compile(r"[國人難市]民法|(?<!及)移民法|警察法(?:規(?!定)|[制令])|罪刑法定"
                              r"|(?<!及)(?:羈押|監察)法[定院官]")


def _question_laws(item, law_names):
    """The statutes a question is about, for the wrong-answer book: linked by the index, else named in its text."""
    linked = sorted(item.get("articles") or [], key=lambda row: row.get("method") != "explicit")
    laws = list(dict.fromkeys(row["law_name"] for row in linked))
    if laws:
        return laws[:3]

    def named(text):
        return last_named_law(_NOT_A_NAMED_LAW.sub("", "".join(str(text or "").split())), law_names, law_aliases())

    law = named(item.get("stem"))
    if law:
        return [law]
    # options naming different laws are mostly distractors
    choices = {named(option) for option in (item.get("options") or {}).values()} - {None}
    return list(choices) if len(choices) == 1 else []


def _wrong_answer_data(incorrect):
    law_names, data = _essay_law_names(), []
    for _, _, item in incorrect:
        appearances = item.get("appears_in") or item.get("citations") or [{}]
        citation = appearances[0]
        data.append({
            "question_id": item.get("question_id"),
            "year": citation.get("year"),
            "category": citation.get("category"),
            "subject": citation.get("subject"),
            "number": citation.get("number"),
            "stem": " ".join(str(item.get("stem") or "").split())[:120],
            "laws": _question_laws(item, law_names),
        })
    return data


def _quiz_answer_text(item):
    status = item.get("answer_status")
    if status == "free":
        return "送分"
    values = _quiz_answer_values(item)
    if status in {"multiple", "other"} and values:
        return "或".join(str(value) for value in values)
    return str(item.get("answer") or "未解析")


def _quiz_answer_values(item):
    values = item.get("answer_values") or []
    given = item.get("answer") or item.get("answer_raw")  # the corpus keeps "A或C" only as the raw text of an "other"
    if item.get("answer_status") in {"multiple", "other"} and not values and given:
        values = re.split(r"\s*(?:或|、|/|,|，)\s*", str(given))
    return values


def _quiz_answer_uncertain(item):
    misnumbered = any(row.get("archive_number") != row.get("official_number")
                      for row in item.get("question_numbers") or [])
    # answer_confidence is only "disputed" (= has conflicts) or "unknown" for every question, so it adds nothing here
    return bool(item.get("answer_conflicts") or misnumbered)


def _quiz_answer_candidates(item):
    values = [row.get("value") for row in item.get("answer_conflicts", []) if row.get("value")]
    return values or _quiz_answer_values(item) or ([item.get("answer")] if item.get("answer") else [])


def _quiz_citations(item):
    citations = list(item.get("citations") or item.get("appears_in") or [])
    appearances = item.get("appears_in") or []
    if appearances:
        primary = appearances[0]
        keys = ("year", "category", "subject", "number")
        citations.sort(key=lambda citation: not all(
            primary.get(key) is None or citation.get(key) == primary.get(key) for key in keys))
    lines = []
    groups = group_citations(citations)
    for group in groups[:1]:
        citation = group[0]
        categories = "、".join(sorted({str(row.get("category")) for row in group if row.get("category")}))
        details = "／".join((str(citation.get("year") or "未解析"), categories or "未解析",
                             str(citation.get("subject") or "未解析")))
        details += f"／第 {citation.get('number', '未解析')} 題"
        urls = []
        question_url = citation.get("question_pdf_url")
        if _is_official_exam_pdf(question_url, file_type="Q"):
            urls.append(f"[考選部試題 PDF]({quote(question_url, safe=':/?&=%#-._~+;,')})")
        answer_urls = [row.get("answer_pdf_url") for row in group]
        answer_url = next((url for url in answer_urls if _is_official_exam_pdf(url, file_type="M")), None)
        if not _is_official_exam_pdf(answer_url, file_type="M"):
            answer_url = next((url for url in answer_urls if _is_official_exam_pdf(url, file_type="S")), None)
        if (not _is_official_exam_pdf(answer_url, file_type="M")
                and not _is_official_exam_pdf(answer_url, file_type="S")):
            answer_url = next((url for url in item.get("answer_source_urls", [])
                               if _is_official_exam_pdf(url, file_type="M")), None)
        if not _is_official_exam_pdf(answer_url, file_type="M") and not _is_official_exam_pdf(answer_url, file_type="S"):
            answer_url = next((url for url in item.get("answer_source_urls", [])
                               if _is_official_exam_pdf(url, file_type="S")), None)
        if _is_official_exam_pdf(answer_url, file_type="M"):
            urls.append(f"[考選部答案 PDF]({quote(answer_url, safe=':/?&=%#-._~+;,')})")
        elif _is_official_exam_pdf(answer_url, file_type="S"):
            urls.append(f"[考選部原始答案 PDF]({quote(answer_url, safe=':/?&=%#-._~+;,')})")
        lines.append(details + ("；" + "、".join(urls) if urls else ""))
    if len(groups) > 1:
        lines.append(f"另有 {len(groups) - 1} 筆出處")
    return "；".join(dict.fromkeys(lines)) or "出處未解析"


def _render_quiz_questions(results, warning="", requested=5, seed=None):
    if not results and warning == _QUIZ_NO_TOPIC:
        return warning
    if not results:
        return (warning + "\n\n" if warning else "") + "沒有找到符合條件的選擇題，請換個主題、年度或類科再試。"
    lines = []
    lines.extend(notice for notice in warning.split("\n\n")
                 if notice.startswith((_NO_YEAR, _TOO_MANY, LOW_CONFIDENCE_NOTICE)))
    for index, item in enumerate(results, 1):
        citations = item.get("appears_in") or item.get("citations") or [{}]
        citation = citations[0]
        header = "／".join(str(citation.get(key) or "未解析")
                           for key in ("year", "category", "subject"))
        lines.append(f"第 {index} 題（{header}）")
        if item.get("passage"):
            lines.append("題組文章：" + escape(" ".join(item["passage"].split())))
        lines.append("題幹：" + escape(" ".join(str(item.get("stem") or "").split())))
        lines.extend(escape(f"({key}) {' '.join(str(value).split())}")
                     for key, value in sorted(item.get("options", {}).items()))
    requested = min(requested or 5, MAX_QUESTIONS)
    if len(results) < requested:
        lines.append(f"只找到 {len(results)} 題符合條件的選擇題。")
    lines.append("請回覆答案，例如：1.A 2.C 3.B")
    return "  \n".join(lines) + (f"\n\n測驗編號：{seed}" if seed else "")


def _grade_quiz(results, answers):
    if not results:
        return 0, "這次沒有檢索到可計分的題目，請重新出題。", []
    score, lines, incorrect = 0, [], []
    for index, item in enumerate(results, 1):
        selected = answers.get(index)
        status = item.get("answer_status")
        accepted = _quiz_answer_values(item) or [item.get("answer")]
        accepted = {str(answer).strip().upper() for answer in accepted if answer is not None}
        free = status == "free"
        correct = free or (selected is not None and selected in accepted)
        score += bool(correct)
        yours = selected or "未作答"
        official = _quiz_answer_text(item)
        mark = "✓" if correct else "✗"
        note = "（送分）" if free else "（未作答）" if selected is None else ""
        if _quiz_answer_uncertain(item):
            candidates = "、".join(map(str, _quiz_answer_candidates(item)))
            note += "（答案待核實）" + (f"候選答案：{candidates}" if candidates else "")
        lines.append(f"第 {index} 題：你的答案 {yours}，正確答案 {official} {mark}{note}；出處：{_quiz_citations(item)}")
        if not correct and not free:
            incorrect.append((index, selected, item))
    uncertain_count = sum(_quiz_answer_uncertain(item) for item in results)
    summary = [f"得分：{score} / {len(results)}" +
               (f"（{uncertain_count} 題答案待核實）" if uncertain_count else ""), *lines]
    if score == len(results):
        summary.append("全部答對，恭喜！可以再考一次。")
    return score, "\n\n".join(summary), incorrect  # one newline is no break in Markdown: it ran together


def chat(message, history, fresh=False):
    """`fresh`: the frontend's 重新生成 asks for a new answer rather than the cached one."""
    messages = list(history or [])
    if not message or not message.strip():
        messages.extend([{"role": "user", "content": message or ""},
                         {"role": "assistant", "content": "請輸入問題。"}])
        yield messages, ""
        return
    grade_request = _parse_grade_request(message)
    if len(message) > (4000 if grade_request is not None else 2000):
        messages.extend([{"role": "user", "content": message},
                         {"role": "assistant", "content": "批改訊息請勿超過 4,000 字。" if grade_request is not None
                          else "問題請勿超過 2,000 字。"}])
        yield messages, ""
        return

    messages.append({"role": "user", "content": message})
    conversation = _history_text(history)
    # shortcut: answers replay retrieval and can change after index updates; upgrade: retain quiz results per session.
    questions = [item["content"] for item in conversation
                 if item["role"] == "user" and item["content"].strip()
                 # shortcut: source-reference turns break quiz/answer pairing; upgrade: track quiz state per turn.
                 and not _SOURCE_REFERENCE.search(item["content"])]
    if grade_request is not None:
        question, essay_answer = grade_request
        if not question or not essay_answer:
            messages.append({"role": "assistant", "content": _GRADE_FORMAT})
            yield list(messages), ""
            return
        if len(question) > 2000 or len(essay_answer) > 2000:
            messages.append({"role": "assistant", "content": "題目與作答各自請勿超過 2,000 字。"})
            yield list(messages), ""
            return
        results, law_results, elapsed_ms, warning = _search_turn(question, laws=ESSAY_LAW_K)
        ref_results = _search_refs(question)
        def _grade(query, found, found_laws, history=()):
            if ref_results:
                return grade_essay(query, essay_answer, found, found_laws, refs=ref_results)
            return grade_essay(query, essay_answer, found, found_laws)

        result = _cached_chat_answer(
            question, results, law_results, use_cache=False, generate=_grade)
        if result.get("status") == "ok":
            # model prose is sanitized like other replies; the table's own | # - chars survive
            reply = _safe_model_text(result.get("grounded")) or "批改暫時無法完成"
        elif result.get("status") == "disabled":
            reply = "尚未設定 AI 服務，無法批改。"
        elif result.get("status") == "limited":
            reply = "AI 回答已達目前小時上限，請稍後再試。"
        else:
            reply = "批改暫時無法完成。"
        messages.append({"role": "assistant", "content": reply})
        source_message = _chat_sources(results, law_results, refs=ref_results)
        if source_message:
            messages.append(source_message)
        yield list(messages), ""
        return
    answers = _parse_quiz_answers(message)
    quiz_item = _quiz_item(message)
    last_quiz = _last_quiz(questions, conversation, answers is not None) if answers is not None or quiz_item else None
    if last_quiz and answers is not None:
        results, missing_ids, previous_retry = last_quiz
        _, report, incorrect = _grade_quiz(results, answers)
        if missing_ids:
            report += "\n\n未找到或非選擇題，已略過：" + "、".join(missing_ids)
        if len(incorrect) > 10:
            report += "\n\n（錯題超過 10 題，只解析前 10 題。）"
        # A quiz may be answered in several messages: a question skipped in this one is not wrong, and keeps its progress.
        wrong = [row for row in incorrect if row[1] is not None]
        quiz_data = [{"role": "assistant", "metadata": {"title": "錯題資料"},
                      "content": json.dumps(_wrong_answer_data(wrong), ensure_ascii=False)}]
        if previous_retry is not None:
            # the frontend counts the retried questions that are not wrong again as remembered
            quiz_data.append({"role": "assistant", "metadata": {"title": "再考題目"},
                              "content": json.dumps([item.get("question_id") for number, item in enumerate(results, 1)
                                                     if number in answers])})
        explained = ""
        if incorrect:
            # the score is ready at once, the explanation took 53-61 s live; the wrong-answer book is keyed
            # by question, so sending its data with both yields is safe and survives a dropped connection
            if chat_enabled():
                yield [*messages, {"role": "assistant", "content": report + "\n\n正在產生錯題解析…"},
                       *quiz_data], ""
            explained = _explain_quiz([(number, item, (
                f"使用者在第 {number} 題" +
                (f"選了 {selected}、" if selected else "未作答，") +
                f"正確答案 {_quiz_answer_text(item)}，請逐題解釋為什麼 " +
                _quiz_answer_text(item) + " 正確" +
                (f"、{selected} 錯在哪。" if selected else "。")))
                for number, selected, item in incorrect[:10]], "錯題解析：\n\n")
            if not explained and chat_enabled():
                explained = "這次沒有產生錯題解析，可以把題目貼上來再問一次。"
        messages.append({"role": "assistant",
                         "content": report + ("\n\n" + explained if explained else "")})
        messages.extend(quiz_data)
        yield list(messages), ""
        return
    if last_quiz:
        results, number = last_quiz[0], _quiz_number(quiz_item)
        if not 0 < number <= len(results):
            reply = f"這次小考沒有第 {number} 題，共 {len(results)} 題。"
        else:
            item = results[number - 1]
            hint = bool(_WITHHOLD_ANSWER.search(message))
            if hint:
                item = {key: value for key, value in item.items() if not key.startswith("answer")}
            head = f"第 {number} 題" + ("提示：" if hint else f"，考選部答案：{_quiz_answer_text(item)}")
            if chat_enabled():
                yield [*messages, {"role": "assistant", "content": head + "\n\n正在產生解析…"}], ""
            reply = head + "\n\n" + (_explain_quiz([(number, item, (
                f"使用者問測驗第 {number} 題：{message.strip()}\n" + (
                    "使用者還不想知道答案：只提示思考方向與相關規定，不要說出或暗示正確選項。" if hint else
                    f"正確答案 {_quiz_answer_text(item)}，請針對使用者的問題說明。")))])
                or "這次沒有產生解析，可以把題目貼上來再問一次。")
        messages.append({"role": "assistant", "content": reply})
        yield list(messages), ""
        return

    retry_ids = _parse_retry_ids(message)
    if message.startswith(_RETRY_PREFIX) and retry_ids is None:
        messages.append({"role": "assistant", "content":
                         "格式請用「再考一次：題目ID,...」，最多 30 個 16 位小寫英數題目 ID。"})
        yield list(messages), ""
        return
    if retry_ids is not None:
        results = executor.submit(retriever.get_by_ids, retry_ids,
                                  question_types={"choice"}).result()
        found_ids = {item.get("question_id") for item in results}
        missing_ids = [identifier for identifier in retry_ids if identifier not in found_ids]
        text = _render_quiz_questions(results, requested=len(results))
        if missing_ids:
            text = "未找到或非選擇題，已略過：" + "、".join(missing_ids) + "\n\n" + text
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "assistant", "metadata": {"title": "再考題目"},
                         "content": json.dumps([item.get("question_id") for item in results])})
        yield list(messages), ""
        return

    if _QUIZ.search(message):
        prior_questions = _quiz_context(questions)
        earlier = executor.submit(_topic, prior_questions).result()
        seed = secrets.token_hex(4)
        results, _, _, warning = _search_turn(
            message, earlier, context="\n".join(prior_questions[-3:]), choice_only=True, seed=seed)
        messages.append({"role": "assistant", "content": _render_quiz_questions(
            results, warning, _requested_count(message), seed if results else None)})
        yield list(messages), ""
        return
    frequency_law = executor.submit(_frequency_law, message).result() if _FREQUENCY_WORDS.search(message) else None
    if frequency_law:
        stats, frequency_years = executor.submit(_frequency_inputs, frequency_law, message).result()
        messages.extend(_frequency_reply(message, frequency_law, stats, frequency_years))
        yield list(messages), ""
        return
    essay_match = _ESSAY_PREFIX.match(message)
    essay_question = essay_match.group(1).strip() if essay_match else ""
    is_essay = bool(essay_question and essay_enabled())
    revise_answer_id = _essay_revision_id(message, conversation, answers is not None)
    ref_results = []
    reference_query = essay_question if is_essay else message
    if is_essay:
        results, law_results, elapsed_ms, warning = _search_turn(essay_question, laws=ESSAY_LAW_K)
    elif revise_answer_id:
        # revise_essay reads the persisted original question before invoking this callback.
        results, law_results, elapsed_ms, warning = [], [], 0, ""
    elif questions and _SOURCE_REFERENCE.search(message):
        # "[題1] 為什麼…" points at the previous turn's sources: repeat that turn's retrieval so the
        # numbers match. shortcut: history beyond the recent window is not replayed; upgrade: keep
        # each turn's results per session.
        asked = _ESSAY_PREFIX.match(questions[-1]) if essay_enabled() else None
        graded = _parse_grade_request(questions[-1])
        previous_user = next((item["content"] for item in reversed(conversation)
                              if item["role"] == "user"), "")
        answer_id = _essay_answer_id(conversation)
        if asked and asked.group(1).strip():
            # An essay turn searched its question alone, without the prefix.
            reference_query = asked.group(1).strip()
            results, law_results, elapsed_ms, warning = _search_turn(reference_query, laws=ESSAY_LAW_K)
        elif graded and graded[0]:
            # A grading turn searched its parsed question alone, with the essay law count.
            reference_query = graded[0]
            results, law_results, elapsed_ms, warning = _search_turn(reference_query, laws=ESSAY_LAW_K)
        elif (answer_id and not (_ESSAY_PREFIX.match(previous_user)
                                 or _parse_grade_request(previous_user))):
            original_question = read_essay_question(answer_id)
            if original_question:
                reference_query = original_question
                results, law_results, elapsed_ms, warning = _search_turn(reference_query, laws=ESSAY_LAW_K)
            else:
                # Preserve the existing replay behavior when the answer sheet is unavailable.
                reference_query = questions[-1]
                results, law_results, elapsed_ms, warning = _search_turn(
                    reference_query, executor.submit(_topic, questions[:-1]).result(),
                    context="\n".join(questions[-4:-1]))
        else:
            # replay with the context that turn had, so a carried law (那第7條呢) resolves the same way
            reference_query = questions[-1]
            results, law_results, elapsed_ms, warning = _search_turn(
                reference_query, executor.submit(_topic, questions[:-1]).result(),
                context="\n".join(questions[-4:-1]))
    else:
        # _topic reads law names from SQLite, which only the executor thread may touch
        results, law_results, elapsed_ms, warning = _search_turn(
            message, executor.submit(_topic, questions).result(), context="\n".join(questions[-3:]))
    if not revise_answer_id:
        ref_results = _search_refs(reference_query)

    planned_laws = "、".join(law["law_name"] + law["article_no"] for law in law_results if law.get("planned"))
    progress = {"role": "assistant",
                "content": (f"已完成檢索（{len(results)} 題考題、{len(law_results)} 條條文、"
                            f"{len(ref_results)} 筆參考資料），"
                            + (f"已補查{planned_laws}，" if planned_laws else "")
                            + ("正在修改擬答並重新排版…" if revise_answer_id else
                               "正在撰寫申論擬答並排版，通常需要 1–2 分鐘…" if is_essay else "正在整理回答…"))}
    messages.append(progress)
    yield list(messages), ""

    if revise_answer_id:
        def _search_revision_question(question):
            nonlocal results, law_results, ref_results, elapsed_ms, warning
            results, law_results, elapsed_ms, warning = _search_turn(question, laws=ESSAY_LAW_K)
            ref_results = _search_refs(question)
            return (results, law_results, ref_results) if ref_results else (results, law_results)

        def _revise(_query, _results, _laws, history=()):
            return revise_essay(
                revise_answer_id, message, "", _results, _laws,
                search=_search_revision_question)

        answer_result = _cached_chat_answer(
            message, results, law_results, history=conversation,
            use_cache=False, generate=_revise, refs=ref_results)
        if answer_result.get("status") == "expired":
            messages[-1] = {"role": "assistant", "content":
                            f"原擬答已過期，請重新產生擬答。\n\n擬答編號：{_essay_token(revise_answer_id)}"}
            yield list(messages), ""
            return
    elif is_essay:
        # #194: the first draft is ready in ~20 s, layout polishing takes about a minute more
        drafts = queue.SimpleQueue()

        def _essay(query, _results, _laws, history=()):
            kwargs = {"refs": ref_results} if ref_results else {}
            return generate_essay(query, _results, _laws, history=history,
                                  progress=drafts.put, **kwargs)

        pending = _essay_runner.submit(
            _cached_chat_answer, essay_question, results, law_results,
            history=conversation, use_cache=False, generate=_essay)
        while True:
            try:
                draft = drafts.get(timeout=0.5)
            except queue.Empty:
                if pending.done():
                    break
                continue
            messages[-1] = {"role": "assistant", "content":
                            "✍️ 初稿完成，正在排版與檢查（通常再 1–3 分鐘），內容可能再調整：\n\n" + _essay_reply(draft)}
            yield list(messages), ""
        answer_result = pending.result()
    else:
        answer_result = _cached_chat_answer(
            message, results, law_results, history=conversation,
            use_cache=not conversation and not fresh, refs=ref_results)
    if (is_essay or revise_answer_id) and answer_result.get("status") == "ok" \
            and not answer_result.get("essay"):
        answer_result = {"status": "error", "reason": "模型回應格式錯誤"}
    if answer_result.get("status") == "ok":
        if is_essay or revise_answer_id:
            essay = answer_result["essay"]
            try:
                essay["article_notes"] = executor.submit(
                    _essay_article_notes, essay,
                    # a long statute can push later articles out of the prompt: those were not given either
                    law_results[:(answer_result.get("included") or {}).get("條", len(law_results))]).result()
            except Exception as exc:  # an index without laws: the plain list of numbers still shows
                print(f"article notes skipped: {type(exc).__name__}", file=sys.stderr)
            messages[-1] = {"role": "assistant", "content": _essay_reply(essay, results)}
            saved_question = essay_question if is_essay else read_essay_question(revise_answer_id)
            if saved_question:
                messages.append({
                    "role": "assistant", "metadata": {"title": "__essay_payload__"},
                    "content": json.dumps({
                        "question": saved_question[:2000],
                        "title": essay.get("title"),
                        "sections": [{"heading": section.get("heading"),
                                      "text": section.get("text")}
                                     for section in essay.get("sections") or []],
                    }, ensure_ascii=False),
                })
            low_confidence_without_laws = _low_confidence_without_laws(results, law_results, ref_results)
            seen = answer_result.get("included") or {
                "題": len(results), "條": len(law_results), "參": len(ref_results)}
            judgments = answer_result.get("judgments") or []
            source_results = [] if low_confidence_without_laws else results[:seen.get("題", 0)]
            source_laws = [] if low_confidence_without_laws else law_results[:seen.get("條", 0)]
            source_refs = [] if low_confidence_without_laws else ref_results[:seen.get("參", 0)]
            if not low_confidence_without_laws or judgments:
                source_message = _chat_sources(
                    source_results, source_laws, judgments=judgments[:seen.get("判", 0)],
                    refs=source_refs)
            elif source_refs:
                source_message = _chat_sources([], [], refs=source_refs)
            else:
                source_message = None
            if source_message:
                messages.append(source_message)
            yield list(messages), ""
            return
        web = answer_result.get("web") or []
        judgments = answer_result.get("judgments") or []
        parts = []
        if essay_question and (os.environ.get("RAG_ESSAY_MCP_DIR") or "").strip():
            # the bundled sheet service was set up but is not running; say why no sheet came back
            parts.append("⚠️ 申論答題紙服務目前沒有啟動，以下是一般回答，沒有答題紙檔案。請通知站主重新啟動網站。")
        parts.extend(notice for notice in warning.split("\n\n") if notice.startswith((_NO_YEAR, _TOO_MANY, _LAW_STATUS)))
        if answer_result.get("grounded"):
            parts.append(_safe_model_text(answer_result["grounded"]))
        if any(isinstance(citation, str) and citation.startswith("[網")
               for citation in answer_result.get("citations") or []):
            parts.append("🌐 標示 [網n] 的內容來自網路搜尋摘要，不是官方來源，請點開來源核對。")
        if any(isinstance(citation, str) and citation.startswith("[判")
               for citation in answer_result.get("citations") or []):
            parts.append(
                "⚖️ 標示 [判n] 的內容是裁判書摘錄，可能是當事人的主張而不是法院的見解，也可能已被變更，請點開全文核對。"
            )
        if any(isinstance(citation, str) and citation.startswith("[參")
               for citation in answer_result.get("citations") or []):
            parts.append(
                "📚 標示 [參n] 的內容來自小飛象免費題庫第三方備考資料，僅供整理架構與重點；"
                "請勿視為官方或現行法規依據，並可點開來源核對。"
            )
        if answer_result.get("supplement"):
            parts.append(
                "⚠️ 以下不是出自題庫或法條，是 AI 依自身知識回答，未經查證；"
                "條號、數字請自行核對。\n\n"
                + _safe_model_text(answer_result["supplement"])
            )
        messages[-1] = {"role": "assistant", "content": "\n\n".join(parts)}
        low_confidence_without_laws = _low_confidence_without_laws(results, law_results, ref_results)
        if not low_confidence_without_laws or web or judgments:
            # Number only what the model was given, so citation ids match the answer.
            seen = answer_result.get("included") or {
                "題": len(results), "條": len(law_results), "參": len(ref_results)}
            source_results = [] if low_confidence_without_laws else results[:seen.get("題", 0)]
            source_laws = [] if low_confidence_without_laws else law_results[:seen.get("條", 0)]
            source_refs = [] if low_confidence_without_laws else ref_results[:seen.get("參", 0)]
            source_message = _chat_sources(
                source_results, source_laws, web=web, judgments=judgments,
                hide_answers=bool(_QUIZ.search(message)), refs=source_refs)
            if source_message:
                messages.append(source_message)
    else:
        if revise_answer_id:
            reason = {
                "conflict": "這份擬答剛被其他操作修改，請重新產生或再試一次。",
                "partial": "擬答可能已部分更新，請重新產生或再試一次。",
                "expired": "原擬答已過期，請重新產生擬答。",
                "limited": "AI 回答已達目前小時上限，請稍後再試。",
                "disabled": "尚未設定 AI 服務，無法修改擬答。",
            }.get(answer_result.get("status"), "排版服務暫時無法使用，請稍後再試。")
            messages[-1] = {"role": "assistant", "content":
                            f"{reason}\n\n擬答編號：{_essay_token(revise_answer_id)}"}
            yield list(messages), ""
            return
        if answer_result.get("status") == "disabled":
            reason = "未設定 AI 金鑰，以下是檢索結果："
        elif answer_result.get("status") == "limited":
            reason = "AI 回答已達本小時上限，以下是檢索結果："
        else:
            detail = answer_result.get("reason") or "模型服務錯誤"
            reason = f"AI 回答暫時無法產生（{escape(str(detail))}），以下是檢索結果："
        messages[-1] = {
            "role": "assistant",
            "content": reason + "\n\n" + _search_output(
                results, law_results, elapsed_ms, warning, ref_results
            ),
        }
    yield list(messages), ""


def _store_job(job_id, status, messages):
    with _answer_lock:
        _jobs.pop(job_id, None)
        _jobs[job_id] = (time.monotonic() + _ANSWER_CACHE_SECONDS, {"status": status, "messages": messages})
        finished = [key for key, (_, job) in _jobs.items() if job["status"] != "running"]
        for key in finished[:max(0, len(_jobs) - _JOBS_MAX)]:
            del _jobs[key]


def _run_chat_job(job_id, message, history, fresh):
    start, reply, status = len(history or []), [], "error"
    try:
        for messages, _ in chat(message, history, fresh):
            reply = messages[start:]  # this turn only; the browser already has the rest
            _store_job(job_id, "running", reply)
        status = "done"
    except Exception as exc:
        print(f"chat job failed: {type(exc).__name__}", file=sys.stderr)
    _store_job(job_id, status, reply)


def chat_job(job_id, message=None, history=None, fresh=False):
    """Start one turn (message given) or read it (None); the same id never starts twice.

    Gradio drops a turn when the browser's stream breaks, so a phone that locked during an essay lost an answer
    the server had finished. The browser picks a random id and polls instead. Kept in memory for an hour: a
    restart loses it.
    """
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        return {"status": "unknown", "messages": []}
    with _answer_lock:
        cached = _jobs.get(job_id)
        if cached and cached[0] > time.monotonic():
            return dict(cached[1])
        if message is None:
            return {"status": "unknown", "messages": []}
        job = {"status": "running", "messages": []}
        _jobs[job_id] = (time.monotonic() + _ANSWER_CACHE_SECONDS, job)
    _chat_runner.submit(_run_chat_job, job_id, message, history, fresh)
    return dict(job)


def report_status():
    return {"enabled": bool(os.environ.get("GITHUB_ISSUE_TOKEN", "").strip())}


def reexport_essay(payload, request):
    """Validate saved essay data and create a fresh answer-sheet export without a model."""
    if (not isinstance(payload, dict) or set(payload) != {"question", "title", "sections"}
            or not isinstance(payload["question"], str) or not payload["question"].strip()
            or len(payload["question"]) > 2000
            or not isinstance(payload["title"], str) or not payload["title"].strip()
            or len(payload["title"]) > 100
            or not isinstance(payload["sections"], list)
            or not 1 <= len(payload["sections"]) <= 8):
        return {"ok": False, "message": "擬答資料格式不正確。", "files": []}
    sections = []
    total = 0
    for index, section in enumerate(payload["sections"], 1):
        if (not isinstance(section, dict) or set(section) != {"heading", "text"}
                or not isinstance(section["heading"], str) or len(section["heading"]) > 60
                or not isinstance(section["text"], str) or not section["text"].strip()
                or len(section["text"]) > 3000):
            return {"ok": False, "message": "擬答資料格式不正確。", "files": []}
        total += len(section["heading"]) + len(section["text"])
        sections.append({"id": f"s{index}", "heading": section["heading"], "text": section["text"]})
    if total > 12000:
        return {"ok": False, "message": "擬答資料超過長度限制。", "files": []}
    if _report_rate_limited(request):
        return {"ok": False, "message": "重新產生次數已達上限，請稍後再試。", "files": []}
    try:
        template_id, _, _ = _essay_sheet()
        created = _essay_call("create_answer", {
            "templateId": template_id, "title": payload["title"],
            "question": payload["question"], "sections": _essay_sheet_sections(sections),
        })
        answer = created["answer"]
        answer_id, version = answer["id"], int(answer["version"])
        checked = _essay_call("check_layout", {"answerId": answer_id})
        if int(checked["version"]) != version:
            raise ValueError("essay service error")
        # same rule as generate_essay: over the point-based cap still prints, over the sheet does not
        layout = _essay_limit_layout(_essay_layout(checked["layout"]),
                                     _essay_line_limit(_essay_question_points(payload["question"])))
        if not layout["sheetFits"]:
            return {"ok": False,
                    "message": f"超出答題紙 {layout['sheetOverflowLines']} 行，未產生檔案。",
                    "files": [], "layout": layout}
        exported = _essay_call("export_answer", {
            "answerId": answer_id, "expectedVersion": version, "formats": ["pdf", "docx"],
        })
        files = exported.get("files")
        if not isinstance(files, list):
            raise ValueError("essay service error")
        safe_files = []
        for item in files:
            if not isinstance(item, dict) or item.get("format") not in ("pdf", "docx"):
                continue
            # same publishing as _essay_reply: a local layout service's links are copied to a public path
            url = _public_essay_url(item.get("downloadUrl"), item["format"])
            url = quote(str(url or ""), safe=":/?#@!$&*+,;=%-._~")
            if _valid_http_url(url):
                safe_files.append({"format": item["format"], "url": url})
        return {"ok": True, "files": safe_files, "layout": layout}
    except Exception:
        return {"ok": False, "message": "重新產生檔案失敗，請稍後再試。", "files": []}


def _redact_report_text(value):
    for pattern in (_REPORT_EMAIL, _REPORT_MOBILE, _REPORT_LANDLINE, _REPORT_NATIONAL_ID):
        value = pattern.sub("[已遮蔽]", value)
    # a public issue would notify any @user named in the text, and </details> would break the fold
    return value.replace("@", "@" + chr(0x200B)).replace("</details", "&lt;/details")


def _report_rate_limited(request, now=None):
    now = time.time() if now is None else now
    # Spaces sit behind a proxy, so client.host may be the same for everyone
    forwarded = (getattr(request, "headers", None) or {}).get("x-forwarded-for", "")
    client = (forwarded.split(",")[0].strip() if forwarded else None)         or getattr(getattr(request, "client", None), "host", None) or "unknown"
    client_key = hashlib.sha256(_report_rate_salt + str(client).encode("utf-8")).hexdigest()
    cutoff = now - 3600
    with _report_lock:
        while _report_global_requests and _report_global_requests[0] <= cutoff:
            _report_global_requests.popleft()
        client_requests = _report_client_requests.get(client_key, deque())
        while client_requests and client_requests[0] <= cutoff:
            client_requests.popleft()
        if len(_report_global_requests) >= 30 or len(client_requests) >= 3:
            if not client_requests:
                _report_client_requests.pop(client_key, None)
            return True
        if client_key not in _report_client_requests:
            _report_client_requests[client_key] = client_requests
        _report_global_requests.append(now)
        client_requests.append(now)
    return False


def _post_github_issue(repo, token, issue, *, with_label=True):
    payload = dict(issue)
    if with_label:
        payload["labels"] = ["user-report"]
    request = URLRequest(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if with_label and exc.code == 422:
            return _post_github_issue(repo, token, issue, with_label=False)
        raise


def report_error(question, answer, note, question_ids, request: object):
    """Create a public GitHub issue from a user's report."""
    token = os.environ.get("GITHUB_ISSUE_TOKEN", "").strip()
    if not token:
        return {"ok": False, "message": "回報功能目前未啟用", "url": None}
    fields = ((question, 500), (answer, 3000), (note, 1000))
    if any(not isinstance(value, str) for value, _ in fields):
        return {"ok": False, "message": "回報內容格式不正確", "url": None}
    if not isinstance(question_ids, list) or len(question_ids) > 20 or any(
            not isinstance(identifier, str) or not _REPORT_ID.fullmatch(identifier)
            for identifier in question_ids):
        return {"ok": False, "message": "題目 ID 格式不正確", "url": None}
    if _report_rate_limited(request):
        return {"ok": False, "message": "回報太頻繁，請稍後再試", "url": None}

    question, answer, note = (
        _redact_report_text(value[:limit]) for value, limit in fields
    )
    repo = os.environ.get("GITHUB_ISSUE_REPO", "Reese-max/police-exam-archive").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return {"ok": False, "message": "回報服務設定錯誤", "url": None}
    title_question = question[:30].strip() or "未提供題目"
    body = [
        "此回報由使用者從 AI 助理送出，內容公開", "",
        "### 題目 ID 清單",
        "\n".join(f"- `{identifier}`" for identifier in question_ids) or "- 無", "",
        "### 使用者問句", question, "", "### AI 回答", "<details>",
        "<summary>展開查看回答</summary>", "", answer, "", "</details>", "",
        "### 使用者補充", note,
    ]
    commit = next((os.environ.get(name, "").strip() for name in
                   ("SPACE_COMMIT", "GIT_COMMIT", "GITHUB_SHA", "CI_COMMIT_SHA")
                   if os.environ.get(name, "").strip()), "")
    if commit:
        body.extend(("", "### Space 版本", f"`{commit}`"))
    issue = {"title": f"使用者回報：{title_question}", "body": "\n".join(body)}
    try:
        created = _post_github_issue(repo, token, issue)
        url = created.get("html_url") if isinstance(created, dict) else None
        if not isinstance(url, str) or not url.startswith(f"https://github.com/{repo}/issues/"):
            return {"ok": False, "message": "建立回報失敗，請稍後再試", "url": None}
        return {"ok": True, "message": "已送出，感謝回報", "url": url}
    except Exception:
        # Do not return or log urllib exceptions: their details may contain request metadata.
        return {"ok": False, "message": "建立回報失敗，請稍後再試", "url": None}


def search(query):
    # SQLite connections and the model stay on their single owning thread.
    return executor.submit(run_search, query).result()


def _frontend_html(web):
    src = f"gradio_api/file={web.as_posix()}/index.html"
    if essay_enabled():
        src += "?essay=1"
    return (
        f'<iframe src="{escape(src, quote=True)}" title="警察考古題 AI 助理" '
        'style="position:fixed;inset:0;width:100%;height:100%;border:0;'
        'z-index:1000;background:#fff"></iframe>'
    )


def _mcp_routes():
    """The MCP endpoint; the site must still start without it."""
    try:
        sys.path.insert(0, str(HERE))
        import exam_mcp
        return exam_mcp.routes(sys.modules[__name__])
    except Exception as exc:
        print(f"MCP endpoint disabled: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def main():
    import gradio as gr
    # Gradio 5.x warns on any allow_tags other than True; the explicit False below already answers it.
    warnings.filterwarnings("ignore", message="The default value of 'allow_tags'", category=DeprecationWarning)
    executor.submit(initialize, index_path()).result()
    _start_essay_mcp()
    frontend_built = (WEB / "index.html").is_file()
    static_paths = ([WEB] if frontend_built else [])
    if ESSAY_LOCAL is not None:
        static_paths.append(ESSAY_LOCAL[1])
    if static_paths:
        gr.set_static_paths(paths=static_paths)
    with gr.Blocks(title="警察考古題 AI 助理") as demo:
        if frontend_built:
            gr.HTML(_frontend_html(WEB))
        gr.Markdown("# 警察考古題 AI 助理\n"
                    "AI 回答僅供參考，請以考選部公告與現行條文為準。\n\n"
                    "範例問題：警察何時可以查證身分？｜警察職權行使法第 6 條規定什麼？｜"
                    "考古題中的答案和現行法條不同時應如何判斷？", visible=not frontend_built)
        # Hidden, not removed: the /chat API is defined by these components.
        chatbot = gr.Chatbot(type="messages", height=600, visible=not frontend_built, allow_tags=False)
        with gr.Row(visible=not frontend_built):
            question = gr.Textbox(label="訊息", placeholder="輸入問題或接續追問…",
                                  lines=1, scale=8)
            submit = gr.Button("送出", variant="primary", scale=1)
        # One shared group: up to 30 people wait on the model at once; retrieval stays on `executor`.
        # One listener for both triggers: a second one would need api_name=False, removed in Gradio 6.
        fresh = gr.Checkbox(value=False, visible=False)
        gr.on([question.submit, submit.click], chat, inputs=[question, chatbot, fresh],
              outputs=[chatbot, question], api_name="chat", concurrency_limit=30, concurrency_id="chat")
        # The React page uses this one; `chat` stays for the page without a build and for tabs opened before an
        # update. queue=False: one plain request per poll. A Textbox, since gr.JSON came back as a Python repr.
        gr.on([gr.Button(visible=False).click],
              lambda *args: json.dumps(chat_job(*args), ensure_ascii=False),
              inputs=[gr.Textbox(visible=False), question, chatbot, fresh], outputs=[gr.Textbox(visible=False)],
              api_name="chat_job", queue=False)
        status_trigger = gr.Button(visible=False)
        report_trigger = gr.Button(visible=False)
        report_inputs = [gr.Textbox(visible=False) for _ in range(3)]
        report_ids = gr.JSON(visible=False)
        report_output = gr.JSON(visible=False)
        gr.on([status_trigger.click], report_status, inputs=[], outputs=[gr.JSON(visible=False)],
              api_name="report_status")

        def _report_with_request(question, answer, note, question_ids, request: gr.Request):
            return report_error(question, answer, note, question_ids, request)

        gr.on([report_trigger.click], _report_with_request,
              inputs=[*report_inputs, report_ids], outputs=[report_output], api_name="report_error")
        ocr_input = gr.Textbox(visible=False)
        ocr_output = gr.JSON(visible=False)
        ocr_input.submit(ocr_image, inputs=ocr_input, outputs=ocr_output, api_name="ocr_image")
        essay_input = gr.JSON(visible=False)
        essay_output = gr.JSON(visible=False)
        essay_trigger = gr.Button(visible=False)

        def _reexport_with_request(payload, request: gr.Request):
            return reexport_essay(payload, request)

        gr.on([essay_trigger.click], _reexport_with_request,
              inputs=[essay_input], outputs=[essay_output], api_name="reexport_essay")
    host = os.environ.get("RAG_HOST", "0.0.0.0" if os.environ.get("SPACE_ID") else "127.0.0.1")
    demo.queue(default_concurrency_limit=1).launch(
        server_name=host, server_port=int(os.environ.get("RAG_PORT", "7860")), show_error=True,
        app_kwargs={"routes": _mcp_routes()})


if __name__ == "__main__":
    main()
