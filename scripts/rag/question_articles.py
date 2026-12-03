"""Build question-to-law-article links using citations, then existing vectors."""

import argparse
import json
import random
import re
import sqlite3
from pathlib import Path

import numpy as np

if __package__:
    from .retrieval import ARTICLE_REFERENCE, _article_number, law_aliases
else:
    from retrieval import ARTICLE_REFERENCE, _article_number, law_aliases


VERSION = 4
SAMPLE_SEED = 166
# Manual review (#166): unnamed vector >= 0.80 was 8/8 right; a named law at 0.65 was 7/17, at >= 0.80 4/5.
# Naming a law only narrows the candidates, it does not lower the bar.
VECTOR_MIN_SCORE = 0.80
NAMED_LAW_MIN_SCORE = 0.80
_SUBSIDIARY = ("施行細則", "細則")
_SENTENCE_END = re.compile(r"[\u3002\uff1f\uff01\uff1b\n.!?;]")


def _question_text(doc):
    parts = []
    for key in ("stem", "text", "passage", "passage_intro", "passage_group"):
        value = doc.get(key)
        if isinstance(value, str):
            parts.append(value)
    options = doc.get("options")
    if isinstance(options, dict):
        parts.extend(value for value in options.values() if isinstance(value, str))
    elif isinstance(options, list):
        parts.extend(value for value in options if isinstance(value, str))
    return "\n".join(parts)


def _law_mentions(text, law_names, aliases):
    labels = {(name, name) for name in law_names}
    labels.update((alias, name) for alias, name in aliases.items() if name in law_names)
    candidates = sorted(
        ((match.start(), match.end(), label, canonical)
         for label, canonical in labels
         for match in re.finditer(re.escape(label), text)),
        key=lambda item: (-(item[1] - item[0]), item[0], item[2]),
    )
    accepted = []
    occupied = set()
    for start, end, label, canonical in candidates:
        span = set(range(start, end))
        if not span.isdisjoint(occupied):
            continue
        occupied.update(span)
        # "某法施行細則第6條" cites the regulation, not the act: keep the span so the article binds to it, but map to nothing
        accepted.append((start, end, label, None if text.startswith(_SUBSIDIARY, end) else canonical))
    return sorted(accepted)


def _explicit_matches(text, law_names, aliases):
    mentions = _law_mentions(text, law_names, aliases)
    found = set()
    for match in ARTICLE_REFERENCE.finditer(text):
        sentence_start = max((end for boundary in _SENTENCE_END.finditer(text[:match.start()])
                              for end in [boundary.end()]), default=0)
        law = next((mention for mention in reversed(mentions)
                    if sentence_start <= mention[0] < match.start()), None)
        if law is None or law[3] is None:
            continue
        number = str(_article_number(match[1]))
        if match[2] or match[3]:
            number += f"-{_article_number(match[2] or match[3])}"
        found.add((law[3], f"第{number}條"))
    return found


def _is_english(text):
    non_whitespace = sum(not char.isspace() for char in text)
    return non_whitespace > 0 and sum(char.isascii() and char.isalpha() for char in text) / non_whitespace >= 0.5


def build_question_articles(connection, *, min_score=VECTOR_MIN_SCORE,
                            named_law_min_score=NAMED_LAW_MIN_SCORE):
    """Rebuild links in-place. Explicit citations are retained at any score."""
    connection.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    law_names = {row[0] for row in connection.execute("SELECT DISTINCT law_name FROM law_articles")}
    aliases = law_aliases()
    articles = {(law, number): identifier for identifier, law, number in connection.execute(
        "SELECT id, law_name, article_no FROM law_articles")}
    law_by_article = {identifier: law for (law, _), identifier in articles.items()}
    connection.execute("DROP TABLE IF EXISTS question_articles")
    connection.execute(
        "CREATE TABLE question_articles (question_id TEXT NOT NULL, article_id TEXT NOT NULL, "
        "method TEXT NOT NULL CHECK(method IN ('explicit','vector')), score REAL NOT NULL, "
        "PRIMARY KEY(question_id, article_id))"
    )

    explicit_by_question = {}
    named_laws_by_question = {}
    for question_id, raw_doc in connection.execute("SELECT question_id, doc_json FROM questions"):
        text = _question_text(json.loads(raw_doc))
        mentions = _law_mentions(text, law_names, aliases)
        named_laws_by_question[question_id] = {mention[3] for mention in mentions if mention[3]}
        matches = _explicit_matches(text, law_names, aliases)
        ids = {articles[match] for match in matches if match in articles}
        explicit_by_question[question_id] = ids
        connection.executemany(
            "INSERT OR IGNORE INTO question_articles VALUES (?, ?, 'explicit', 1.0)",
            ((question_id, article_id) for article_id in ids),
        )

    rows = connection.execute(
        "SELECT q.question_id, v.embedding FROM question_vectors q "
        "JOIN vectors v ON v.vector_id=q.vector_id "
        "WHERE q.vector_id LIKE 'q:%' AND v.embedding IS NOT NULL "
        "ORDER BY q.question_id, q.vector_id"
    ).fetchall()
    question_vectors = {}
    for question_id, blob in rows:
        question_vectors.setdefault(question_id, []).append(np.frombuffer(blob, dtype="<f4"))
    law_rows = connection.execute(
        "SELECT article_id, embedding FROM law_vectors ORDER BY article_id"
    ).fetchall()
    law_ids = [row[0] for row in law_rows]
    law_matrix = np.stack([np.frombuffer(row[1], dtype="<f4") for row in law_rows]) if law_rows else np.empty((0, 0))
    if law_matrix.size:
        if len({len(vector) for vectors in question_vectors.values() for vector in vectors}) != 1:
            raise ValueError("Question vector dimensions do not match")
        dimension = next(iter(question_vectors.values()))[0].size if question_vectors else law_matrix.shape[1]
        if law_matrix.shape[1] != dimension:
            raise ValueError("Question and law vector dimensions do not match")
        law_norms = np.linalg.norm(law_matrix, axis=1)
        if np.any(law_norms == 0):
            raise ValueError("Law index contains a zero vector")
        law_matrix = law_matrix / law_norms[:, None]
        for question_id, vectors in question_vectors.items():
            if explicit_by_question.get(question_id):
                continue
            raw_doc = connection.execute("SELECT doc_json FROM questions WHERE question_id=?", (question_id,)).fetchone()
            question_text = _question_text(json.loads(raw_doc[0])) if raw_doc else ""
            if _is_english(question_text):
                continue
            named_laws = named_laws_by_question.get(question_id, set())
            candidates = [index for index, article_id in enumerate(law_ids)
                          if not named_laws or law_by_article[article_id] in named_laws]
            if not candidates:
                continue
            vector = np.mean(np.stack(vectors), axis=0)
            norm = np.linalg.norm(vector)
            if norm == 0:
                continue
            scores = law_matrix[candidates] @ (vector / norm)
            best = int(np.argmax(scores))
            index = candidates[best]
            score = float(scores[best])
            threshold = named_law_min_score if named_laws else min_score
            if score >= threshold:
                connection.execute("INSERT INTO question_articles VALUES (?, ?, 'vector', ?)",
                                   (question_id, law_ids[index], score))
    connection.execute("INSERT OR REPLACE INTO meta VALUES ('question_articles_version', ?)",
                       (json.dumps(VERSION),))
    connection.execute("INSERT OR REPLACE INTO meta VALUES ('question_articles_min_score', ?)",
                       (json.dumps(float(min_score)),))
    connection.execute("INSERT OR REPLACE INTO meta VALUES ('question_articles_named_law_min_score', ?)",
                       (json.dumps(float(named_law_min_score)),))
    connection.execute("CREATE INDEX question_articles_article_idx ON question_articles(article_id)")
    return connection.execute("SELECT count(DISTINCT question_id) FROM question_articles").fetchone()[0]


def export_sample(connection, count, output, *, seed=SAMPLE_SEED):
    rows = connection.execute(
        "SELECT qa.question_id, q.doc_json, a.law_name, a.article_no, a.content, qa.method, qa.score "
        "FROM question_articles qa JOIN questions q USING(question_id) "
        "JOIN law_articles a ON a.id=qa.article_id ORDER BY qa.question_id, qa.article_id"
    ).fetchall()
    law_names = {row[0] for row in connection.execute("SELECT DISTINCT law_name FROM law_articles")}
    aliases = law_aliases()
    random.Random(seed).shuffle(rows)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="\n") as stream:
        for question_id, raw_doc, law_name, article_no, content, method, score in rows[:count]:
            doc = json.loads(raw_doc)
            stream.write(json.dumps({
                "question_id": question_id,
                "question": _question_text(doc)[:400],
                "law_name": law_name,
                "matched_law_name": law_name if method == "explicit" or law_name in {
                    mention[3] for mention in _law_mentions(_question_text(doc), law_names, aliases) if mention[3]
                } else None,
                "article_no": article_no,
                "article": content,
                "method": method,
                "score": score,
            }, ensure_ascii=False) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("--sample", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.sample is not None and (args.sample < 0 or args.out is None):
        parser.error("--sample requires N >= 0 and --out <jsonl>")
    connection = sqlite3.connect(args.db)
    try:
        if args.sample is not None:
            export_sample(connection, args.sample, args.out)
        else:
            total = build_question_articles(connection)
            connection.commit()
            print(json.dumps({"mapped_questions": total, "vector_min_score": VECTOR_MIN_SCORE,
                              "named_law_min_score": NAMED_LAW_MIN_SCORE}))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
