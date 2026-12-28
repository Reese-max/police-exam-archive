#!/usr/bin/env python3
"""Ask the 20 fixed questions of a running site (or a plain chat model) and score the last answer of each.

Scores only what a program can check (articles that must be cited, key terms, seconds); it does not judge writing.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import secrets
from statistics import median
import time
from urllib.request import Request, urlopen

if __package__:
    from .eval_essay import _must_cite
else:
    from eval_essay import _must_cite


ROOT = Path(__file__).resolve().parents[2]
LAW_BLOCK = re.compile(r"^\[條(\d+)\]\s+(\S+) (第[\d-]+條)（", re.M)
MARKER = re.compile(r"\[(題|條|參|網|判)\s*(\d+)\]")


def _post(url, body, headers=None, timeout=300):
    request = Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def readable(messages):
    """The answer alone, with [條n] spelled out as its article: scoring and blind review both need the name, not the number."""
    replies = [item for item in messages if item.get("role") == "assistant"]
    sources = "\n".join(item["content"] for item in replies if (item.get("metadata") or {}).get("title"))
    laws = {number: law + article for number, law, article in LAW_BLOCK.findall(sources)}
    text = "\n\n".join(item["content"] for item in replies if not (item.get("metadata") or {}).get("title"))

    def spell(match):
        return f"（{laws[match[2]]}）" if match[1] == "條" and match[2] in laws else ""
    return MARKER.sub(spell, text).strip(), sorted(laws.values())


def ask_site(url, turns, limit=600):
    history, rows = [], []
    for question in turns:
        job, started, first = secrets.token_hex(16), time.monotonic(), True
        while True:
            # the last value asks for a new answer; a cached one would hide run-to-run differences
            reply = _post(f"{url}/gradio_api/run/chat_job", {"data": [
                job, question if first else None, history if first else None, True]}, timeout=60)
            reply, first = json.loads(reply["data"][0]), False
            if reply["status"] != "running" or time.monotonic() - started > limit:
                break
            time.sleep(1)
        text, laws = readable(reply["messages"])
        rows.append({"question": question, "status": reply["status"], "answer": text, "laws": laws,
                     "seconds": round(time.monotonic() - started, 1)})
        history += reply["messages"]  # a reply holds its own turn only
    return rows


def ask_model(url, model, turns):
    history, rows = [], []
    for question in turns:
        history.append({"role": "user", "content": question})
        started = time.monotonic()
        reply = _post(f"{url}/chat/completions", {"model": model, "messages": history},
                      {"Authorization": "Bearer " + os.environ["EVAL_LLM_API_KEY"]}, timeout=600)
        text = reply["choices"][0]["message"]["content"]
        history.append({"role": "assistant", "content": text})
        rows.append({"question": question, "status": "done", "answer": text, "laws": [],
                     "seconds": round(time.monotonic() - started, 1)})
    return rows


def score(item, rows):
    answer = rows[-1]["answer"]
    hits, targets = _must_cite(answer, item["must_cite"])
    compact = re.sub(r"\s+", "", answer)
    points = [point for point in item["key_points"] if any(word in compact for word in point.split("|"))]
    return {"id": item["id"], "kind": item["kind"], "cited": len(hits), "must_cite": len(targets),
            "missed": [targets[index][0] + "第" + "-".join(str(part) for part in targets[index][1] if part) + "條"
                       for index in range(len(targets)) if index not in hits],
            "points": len(points), "key_points": len(item["key_points"]),
            "seconds": rows[-1]["seconds"], "chars": len(compact)}


def summarize(scores):
    report = {}
    for kind in [*dict.fromkeys(row["kind"] for row in scores), "all"]:
        rows = [row for row in scores if kind in (row["kind"], "all")]
        report[kind] = {"n": len(rows), "median_seconds": median(row["seconds"] for row in rows),
                        **{key: sum(row[key] for row in rows) for key in ("cited", "must_cite", "points", "key_points")}}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", type=Path, default=ROOT / "rag/assistant_eval_set.jsonl")
    parser.add_argument("--out", type=Path, required=True, help="answers and scores; answers already there are kept")
    parser.add_argument("--url", required=True, help="site root, or an OpenAI-compatible /v1 URL with --model")
    parser.add_argument("--model", help="ask this model directly instead (key from EVAL_LLM_API_KEY)")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    items = [json.loads(line) for line in args.set.read_text(encoding="utf-8").splitlines() if line.strip()]
    args.out.mkdir(parents=True, exist_ok=True)

    def run(item):
        path = args.out / f"{item['id']}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        url = args.url.rstrip("/")
        try:
            rows = ask_model(url, args.model, item["turns"]) if args.model else ask_site(url, item["turns"])
        except (OSError, KeyError, ValueError) as exc:
            print(f"{item['id']} failed: {type(exc).__name__}", flush=True)
            return None
        # without a model answer the site shows its search results instead, which would score well by accident
        if any(row["status"] != "done" or not row["answer"] or "以下是檢索結果：" in row["answer"] for row in rows):
            print(f"{item['id']} failed: {[row['status'] for row in rows]}", flush=True)
            return None
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        return rows

    with ThreadPoolExecutor(args.workers) as pool:
        answers = list(pool.map(run, items))
    scores = [score(item, rows) for item, rows in zip(items, answers) if rows]
    report = {"failed": [item["id"] for item, rows in zip(items, answers) if not rows],
              "summary": summarize(scores) if scores else {}, "scores": scores}
    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                          encoding="utf-8", newline="\n")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=1), "failed:", report["failed"])
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
