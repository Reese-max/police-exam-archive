"""The question bank and statutes as read-only MCP tools, for ChatGPT and other MCP clients.

Served by the site's own process at /gradio_api/mcp (Gradio's built-in MCP server would also publish the site's
internal endpoints, and marks nothing as read-only, so clients would ask before every search). No tool calls an AI model.
"""

import asyncio
import json
import re
import secrets
import sys

PATH = "/gradio_api/mcp"  # under gradio_api: every other path goes to Gradio's Node server on the Space
MAX_LAW_CHARS = 12000
_ANSWER_LINK = re.compile(r"、?\[考選部(?:原始)?答案 PDF\]\([^)]*\)")
_ARTICLE = re.compile(r"第?\s*(\d+)(?:\s*[-－之]\s*(\d+))?\s*條?(?:\s*之\s*(\d+))?")

INSTRUCTIONS = """警察特考、三等與四等警察人員考試的考古題（含考選部答案）與現行法條資料庫。全部是唯讀查詢。
使用原則：
1. 引用法條前先用 get_law_articles 或 search_laws 取得原文，不要憑記憶寫條號或條文；有 status_note 的條文（例如尚未施行、經憲法法庭宣告違憲）要告訴使用者。
2. 寫申論前，先用 search_laws 分別查每個子題，再用 get_law_articles 讀該法相關條文；題目問救濟、罰則或程序時，也要查那部法的救濟、罰則或程序條文。可用 search_exam_questions 找相近考題。若另有申論答題紙工具，寫完再交給它排版。
3. 考古題附的是考選部當年的答案；之後修法可能使答案與現行條文不合，發現時請說明。answer_uncertain 為 true 的答案待核實。
4. 出小考時用 make_quiz，只給題目，不要自行猜測或透露答案；使用者作答後用 grade_quiz 計分，再依回傳的條文講解錯題。不要自己編題冒充考古題。
5. 資料庫沒有司法院解釋、憲法法庭判決與法院裁判，也沒有學說；要引用時請說明不是出自本資料庫。
6. 回答附上出處（年度、類科、科目、題號，或法規名稱與條號）。查無資料就直接說查不到。"""


def _schema(required=(), **properties):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_TEXT = {"type": "string", "minLength": 1, "maxLength": 1000}
_YEARS = {"type": "array", "items": {"type": "integer", "minimum": 90, "maximum": 119}, "maxItems": 20,
          "description": "民國年度，例如 [113, 114]；省略為全部年度"}
_CATEGORIES = {"type": "array", "items": {"type": "string", "minLength": 2, "maxLength": 40}, "maxItems": 10,
               "description": "類科名稱，例如 [\"行政警察\"]、[\"資訊管理\"]；省略為全部類科"}


def _count(default, maximum):
    return {"type": "integer", "minimum": 1, "maximum": maximum, "default": default}


# name -> (title, description, input schema)
TOOLS = {
    "search_exam_questions": (
        "查考古題", "依主題搜尋歷屆警察考試的選擇題與申論題，附出處與官方試題 PDF 連結；選擇題附考選部答案，申論題沒有官方答案。要考使用者時改用 make_quiz。",
        _schema(["query"], query={**_TEXT, "description": "主題或題目文字，例如「臨檢 查證身分 要件」"},
                count=_count(5, 15), years=_YEARS, categories=_CATEGORIES,
                question_type={"type": "string", "enum": ["any", "choice", "essay"], "default": "any",
                               "description": "choice 選擇題，essay 申論題"})),
    "search_laws": (
        "查法條", "不知道條號時，用一句話搜尋現行法規條文原文。題目有幾個子題就分開查。知道是哪部法就填 law_name，"
        "只在那部法裡找；不確定就省略，搜尋全部法規。",
        _schema(["query"], query={**_TEXT, "description": "要找的內容，例如「查證身分的必要措施」"},
                law_name={**_TEXT, "maxLength": 60, "description": "法規全名或常用簡稱，例如「警職法」"},
                count=_count(5, 10))),
    "get_law_articles": (
        "讀法條原文", "依法規名稱讀取條文原文。給 articles 就回傳那幾條；不給就從 start_article（預設第一條）依序回傳整部法，"
        "太長時附 next_article 供續讀。寫申論前可用來通讀整部短法規，以免漏掉救濟或罰則條文。",
        _schema(["law_name"], law_name={**_TEXT, "maxLength": 60, "description": "法規全名或常用簡稱，例如「警職法」"},
                articles={"type": "array", "items": {"type": "string", "maxLength": 20}, "maxItems": 30,
                          "description": "條號，例如 [\"6\", \"29\", \"7-1\"]"},
                start_article={"type": "string", "maxLength": 20, "description": "沒有給 articles 時，從這一條開始讀"})),
    "make_quiz": (
        "出小考", "從歷屆考題隨機抽選擇題，只回傳題目與選項，不含答案。同一主題每次抽的題目不同。作答後用 grade_quiz 計分。",
        _schema(["topic"], topic={**_TEXT, "maxLength": 200, "description": "例如「警察職權行使法」「刑法 正當防衛」"},
                count=_count(5, 20), years=_YEARS, categories=_CATEGORIES)),
    "grade_quiz": (
        "小考計分", "用考選部答案替 make_quiz 的作答計分，回傳每題正確答案與出處；答錯的題目另附相關現行條文供講解。",
        _schema(["answers"], answers={
            "type": "array", "minItems": 1, "maxItems": 30, "items": _schema(
                ["question_id", "answer"],
                question_id={"type": "string", "pattern": "^[0-9a-f]{16}$"},
                answer={"type": "string", "maxLength": 1, "description": "A–E；未作答填空字串"})})),
    "article_frequency": (
        "常考條文", "統計某部法規哪些條文最常出現在選擇題與申論題，附各年度題數與例題。條文對應約 94% 準確。",
        _schema(["law_name"], law_name={**_TEXT, "maxLength": 60, "description": "法規全名或常用簡稱"},
                recent_years={"type": "integer", "minimum": 1, "maximum": 20, "description": "只算最近幾年；省略為全部"},
                categories=_CATEGORIES)),
}


def _squash(value):
    return " ".join(str(value or "").split())


def _article_no(text):
    match = _ARTICLE.fullmatch(text.strip())
    if not match:
        raise ValueError(f"看不懂條號「{text}」，請寫成 6 或 7-1。")
    suffix = match[2] or match[3]
    return f"第{int(match[1])}" + (f"-{int(suffix)}" if suffix else "") + "條"


def _article_key(article_no):
    return tuple(int(number) for number in re.findall(r"\d+", article_no))


class Tools:
    """Every method runs on the site's index thread, the only one that may touch SQLite and the embedding model."""

    def __init__(self, app):
        self.app = app

    def _law(self, name):
        names = self.app._essay_law_names()
        wanted = "".join(name.split()).strip("「」《》〈〉")
        found = wanted if wanted in names else self.app.law_aliases().get(wanted)
        if found not in names:
            # 移民法 is 入出國及移民法; but never a law merely named inside another's name (警察法施行細則 is not 警察法)
            longer = [full for full in names if full.endswith(wanted)]
            found = longer[0] if len(longer) == 1 else None
        if not found:
            raise ValueError(f"資料庫沒有「{wanted}」。收錄的法規：" + "、".join(sorted(names)))
        return found

    def _tracks(self, categories):
        """The categories as the site's own question parser spells them (刑事 -> 刑事類科)."""
        aliases, names = self.app._CATEGORY_ALIASES, []
        for name in map(_squash, categories):
            found = next((label for label in (name, name + "類科") if label in aliases), None)
            if not found:
                raise ValueError(f"沒有「{name}」這個類科。可用：" + "、".join(sorted(self.app._GENERIC_TRACKS)))
            names.append(found)
        return names

    @staticmethod
    def _article(law, keys=("law_name", "article_no", "chapter", "content", "law_modified_date", "url",
                            "status_note")):
        return {key: law[key] for key in keys if law.get(key)}

    def _question(self, item, answers=True):
        app, appearances = self.app, item.get("appears_in") or []
        data = {"question_id": item.get("question_id"),
                "type": item.get("type"),
                "passage": _squash(item.get("passage")),
                "stem": _squash(item.get("stem")),
                "options": {key: _squash(value) for key, value in sorted((item.get("options") or {}).items())},
                "appears_in": {key: appearances[0].get(key) for key in ("year", "category", "subject", "number")}
                if appearances else None,
                "appearances_total": len(appearances)}
        if answers and item.get("type") == "choice":
            data["official_answer"] = app._quiz_answer_text(item)
            data["answer_uncertain"] = app._quiz_answer_uncertain(item)
        if answers:
            data["source"] = app._quiz_citations(item)
            if item.get("type") != "choice":  # the answer key covers the multiple-choice part of the paper only
                data["source"] = _ANSWER_LINK.sub("", data["source"])
        if item.get("low_confidence"):
            data["low_confidence"] = True
        return {key: value for key, value in data.items() if value not in ("", {}, None)}

    def search_exam_questions(self, query, count=5, years=(), categories=(), question_type="any"):
        tracks = {track for name in self._tracks(categories) for track in self.app._CATEGORY_ALIASES[name]}
        filters = {"years": set(years) or None, "categories": tracks or None}
        if question_type != "any":
            filters["question_types"] = {question_type}
        found = self.app.retriever.search(query, k=count, mode=self.app.mode, **{**self.app.options, **filters})
        # a shared paper lists up to 30 tracks: cite the one that was asked for
        found = [{**item, "appears_in": sorted(item.get("appears_in") or [], key=lambda row: (
            bool(years) and row.get("year") not in years) or (bool(tracks) and row.get("category") not in tracks))}
            for item in found]
        return {"questions": [self._question(item) for item in found],
                **({} if found else {"note": "查無符合題目，可以放寬年度、類科或換個說法。"})}

    def search_laws(self, query, count=5, law_name=None):
        app = self.app
        options = {key: app.options[key] for key in (
            "keyword_weight", "vector_weight", "rrf_k", "candidates", "expand_abbreviations") if key in app.options}
        found, only = app._search_laws(query, count, options, self._law(law_name) if law_name else None)
        notes = [f"{name}：{note}" for name, note in app._unprinted_articles(query)]
        if only and not law_name:
            notes.append(f"query 寫了《{only}》，所以只在這部法裡找；要找其他法規，請拿掉這個名稱再查一次。")
        return {"articles": [self._article(law) for law in found], **({"notes": notes} if notes else {}),
                **({} if found else {"note": "查無相關條文；可能未收錄，請換個說法或用 get_law_articles 指定法規。"})}

    def get_law_articles(self, law_name, articles=(), start_article=None):
        app, name = self.app, self._law(law_name)
        if articles:
            wanted = list(dict.fromkeys(map(_article_no, articles)))
        else:
            wanted = sorted((row[0] for row in app.retriever.connection.execute(
                "SELECT article_no FROM law_articles WHERE law_name=?", (name,))), key=_article_key)
            if start_article:
                start = _article_key(_article_no(start_article))
                wanted = [article for article in wanted if _article_key(article) >= start]
        found, size, following, chapter, law = [], 0, None, None, None
        # one at a time: 民法 has 1,374 articles, and the site's own searches wait for this thread
        for law in (law for article in wanted for law in app.retriever.get_laws([(name, article)])):
            size += len(law["content"])
            if found and size > MAX_LAW_CHARS:
                following = law["article_no"]
                break
            # the law's own facts go once at the top, and a chapter only where it starts: 32 articles repeated them 32 times
            found.append(self._article(law, ("article_no", "content", "status_note") if law.get("chapter") == chapter
                                       else ("chapter", "article_no", "content", "status_note")))
            chapter = law.get("chapter")
        result = {"law_name": name, "articles": found}
        if law:
            result["law_modified_date"] = law.get("law_modified_date")
            result["url"] = f"https://law.moj.gov.tw/LawClass/LawAll.aspx?pcode={law['pcode']}"
        if following and articles:
            result["remaining"] = wanted[wanted.index(following):]
            result["note"] = "內容太長，remaining 的條文還沒回傳；請把它們放進 articles 再查一次。"
        elif following:
            result["next_article"] = following
            result["note"] = f"內容太長，只到前一條；其餘請從 {following} 續讀。"
        if articles:
            shown = {law["article_no"] for law in found}
            cut = wanted.index(following) if following else len(wanted)
            status = app.load_law_status()
            missing = [article for article in wanted[:cut] if article not in shown]
            if missing:
                result["missing"] = [f"{article}：" + status.get(name + article, {}).get("note", "資料庫沒有這一條，可能不存在或已刪除。")
                                     for article in missing]
        return result

    def make_quiz(self, topic, count=5, years=(), categories=()):
        app = self.app
        # a count left in the topic (20題 警職法) would override the argument
        request = " ".join([f"考我{count}題{app._COUNT.sub(' ', _squash(topic))}", *(f"{year}年" for year in years),
                            *self._tracks(categories)])
        found, _, _, warning = app._search_data(request, choice_only=True, seed=secrets.token_hex(4))
        notes = [note for note in warning.split("\n\n") if note.startswith(app._NO_YEAR) or note == app._QUIZ_NO_TOPIC]
        matched = app._keyword_matched(found) if app.mode == "hybrid" else found
        if matched:
            found = matched  # a narrow year or track leaves few on topic; the rest would be other subjects
        elif found:
            notes.append("沒有完全符合主題的題目，以下題目可能不切題。")
        if len(found) < count:
            notes.append(f"只找到 {len(found)} 題符合條件的選擇題。")
        return {"questions": [self._question(item, answers=False) for item in found],
                "next": "請使用者作答後，把 question_id 與答案交給 grade_quiz。作答前不要透露或猜測答案。",
                **({"notes": notes} if notes else {})}

    def grade_quiz(self, answers):
        app = self.app
        chosen = {row["question_id"]: app.unicodedata.normalize("NFKC", row["answer"]).strip().upper() for row in answers}
        items = app.retriever.get_by_ids(list(chosen), question_types={"choice"})
        score, _, incorrect = app._grade_quiz(items, {
            index: chosen[item["question_id"]] or None for index, item in enumerate(items, 1)})
        wrong = {index for index, _, _ in incorrect}
        results = []
        for index, item in enumerate(items, 1):
            row = {**self._question(item), "your_answer": chosen[item["question_id"]] or "未作答",
                   "correct": index not in wrong}
            if index in wrong:
                linked = sorted(item.get("articles") or [], key=lambda link: link.get("method") != "explicit")[:3]
                row["articles"] = [self._article(law) for law in app.retriever.get_laws(
                    [(link["law_name"], link["article_no"]) for link in linked])]
            results.append(row)
        missing = [identifier for identifier in chosen if identifier not in {item["question_id"] for item in items}]
        return {"score": score, "total": len(items), "results": results,
                **({"missing": missing} if missing else {})}

    def article_frequency(self, law_name, recent_years=None, categories=()):
        name = self._law(law_name)
        stats, years = self.app._frequency_inputs(
            name, " ".join([f"近{recent_years}年" if recent_years else "", *self._tracks(categories), "考題"]))
        return {"law_name": name, "years": sorted(years) if years else "全部",
                "articles": [{**self._article({**row, "law_name": None}), "count": row["count"],
                              "year_distribution": row["year_distribution"],
                              "examples": list(dict.fromkeys(
                                  question["question_id"] for question in row["questions"]))[:3]} for row in stats],
                **({} if stats else {"note": "目前沒有這部法規的出題統計。"})}


def routes(app):
    """Starlette routes for the MCP endpoint; `app` is the running app module."""
    from mcp import types
    from mcp.server import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    server, tools = Server("police-exam-archive", version="1.0.0", instructions=INSTRUCTIONS), Tools(app)

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name=name, title=title, description=description, inputSchema=schema,
                           annotations=types.ToolAnnotations(title=title, readOnlyHint=True, destructiveHint=False,
                                                             idempotentHint=name != "make_quiz", openWorldHint=False))
                for name, (title, description, schema) in TOOLS.items()]

    @server.call_tool()
    async def call_tool(name, arguments):
        if name not in TOOLS:
            raise ValueError("沒有這個工具。")
        # JSON Schema counts 5.0 as an integer, and some clients send every number that way
        arguments = json.loads(json.dumps(arguments), parse_float=lambda number: int(float(number)))
        try:
            result = await asyncio.wrap_future(app.executor.submit(getattr(tools, name), **arguments))
        except ValueError:
            raise  # its message is written for the reader
        except Exception as exc:
            print(f"MCP {name} failed: {type(exc).__name__}", file=sys.stderr)
            raise RuntimeError("查詢失敗，請稍後再試。") from None
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    class Endpoint:
        async def __call__(self, scope, receive, send):
            if scope["method"] != "POST":  # stateless: there is no session to stream or to end
                await JSONResponse({"error": "這是 MCP 端點，請用支援 MCP 的程式連線。"}, 405,
                                   {"Allow": "POST"})(scope, receive, send)
                return
            # one manager per request: it needs a running task group, and Gradio owns the app's lifespan
            manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)
            async with manager.run():
                await manager.handle_request(scope, receive, send)

    return [Route(path, Endpoint()) for path in (PATH, PATH + "/")]
