"""SQLite 存储：同场固定的作品名单、评委分派、评分与成对汇总。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from itertools import combinations

from .summary import build_payload

SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS judges (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assignments (
    judge_id INTEGER NOT NULL REFERENCES judges (id),
    work_id  INTEGER NOT NULL REFERENCES works (id),
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS scores (
    judge_id INTEGER NOT NULL REFERENCES judges (id),
    work_id  INTEGER NOT NULL REFERENCES works (id),
    score    INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    PRIMARY KEY (judge_id, work_id)
);
CREATE TABLE IF NOT EXISTS pair_summaries (
    work_a     INTEGER NOT NULL REFERENCES works (id),
    work_b     INTEGER NOT NULL REFERENCES works (id),
    payload    TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_a, work_b)
);
"""

# 同一场展览固定的作品名单与评委分派（种子数据，系统不提供修改接口）。
SEED_WORKS = [
    (1, "青瓷"), (2, "山水"), (3, "剪纸"),
    (4, "皮影"), (5, "漆器"), (6, "刺绣"),
]
SEED_JUDGES = [
    (1, "评委甲"), (2, "评委乙"), (3, "评委丙"), (4, "评委丁"),
]
SEED_ASSIGNMENTS = [
    (1, 1), (1, 2), (1, 3),
    (2, 1), (2, 2), (2, 4),
    (3, 3), (3, 4), (3, 5),
    (4, 4), (4, 5), (4, 6),
]


def connect(db_path: str) -> sqlite3.Connection:
    # timeout：连接级忙等上限，写者串行等待而不是立刻报 database is locked。
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # WAL：写事务未提交时，读连接仍能看到旧快照（重算期间可查旧结果）。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) AS c FROM works").fetchone()["c"] == 0:
        conn.executemany("INSERT INTO works (id, name) VALUES (?, ?)", SEED_WORKS)
        conn.executemany("INSERT INTO judges (id, name) VALUES (?, ?)", SEED_JUDGES)
        conn.executemany(
            "INSERT INTO assignments (judge_id, work_id) VALUES (?, ?)", SEED_ASSIGNMENTS)
    work_ids = [r["id"] for r in conn.execute("SELECT id FROM works ORDER BY id")]
    for a, b in combinations(work_ids, 2):
        exists = conn.execute(
            "SELECT 1 FROM pair_summaries WHERE work_a=? AND work_b=?", (a, b)).fetchone()
        if exists is None:
            _upsert_pair_summary(conn, a, b)


def _common_judge_rows(conn, work_a, work_b):
    return conn.execute(
        """
        SELECT j.id AS judge_id, sa.score AS score_a, sb.score AS score_b
          FROM judges j
          JOIN assignments aa ON aa.judge_id = j.id AND aa.work_id = ?
          JOIN assignments ab ON ab.judge_id = j.id AND ab.work_id = ?
          LEFT JOIN scores sa ON sa.judge_id = j.id AND sa.work_id = ?
          LEFT JOIN scores sb ON sb.judge_id = j.id AND sb.work_id = ?
         ORDER BY j.id
        """,
        (work_a, work_b, work_a, work_b),
    ).fetchall()


def _upsert_pair_summary(conn, work_a, work_b) -> None:
    rows = _common_judge_rows(conn, work_a, work_b)
    judge_rows = [(r["judge_id"], r["score_a"], r["score_b"]) for r in rows]
    payload = build_payload(work_a, work_b, judge_rows)
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO pair_summaries (work_a, work_b, payload, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (work_a, work_b) DO UPDATE SET
            payload = excluded.payload,
            updated_at = excluded.updated_at
        """,
        (work_a, work_b, json.dumps(payload, ensure_ascii=False), now),
    )


def recompute_pairs_for_judge(conn, judge_id: int):
    """重算所有以该评委为共同评委的作品对，返回作品对列表。

    调用方须已持有写事务：本函数与评分写入在同一事务中提交或回滚，
    保证换报和新汇总一起生效，失败时一起回滚。
    """
    work_ids = [r["work_id"] for r in conn.execute(
        "SELECT work_id FROM assignments WHERE judge_id=? ORDER BY work_id", (judge_id,))]
    pairs = list(combinations(work_ids, 2))
    for a, b in pairs:
        _upsert_pair_summary(conn, a, b)
    return pairs
