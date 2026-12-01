"""SQLite 存储：同场固定的作品名单、评委分派、评分与成对汇总。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from itertools import combinations

from .summary import build_payload, possible_categories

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
-- 已提交的报送回执：成功报分才发号，号递增，回执互不重复。
CREATE TABLE IF NOT EXISTS receipts (
    receipt_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    judge_id     INTEGER NOT NULL REFERENCES judges (id),
    reported_at  TEXT NOT NULL
);
-- 换报留痕：留下某评委对某作品对的原分 -> 新分与结论类别变化，供追查。
-- 回执 0 是升级/建库时写入的起点（同时作为"起点已记"标记），没有新分；
-- 失败回执整体回滚，不留痕。
CREATE TABLE IF NOT EXISTS pair_changes (
    receipt_id      INTEGER NOT NULL,
    judge_id        INTEGER NOT NULL REFERENCES judges (id),
    work_a          INTEGER NOT NULL REFERENCES works (id),
    work_b          INTEGER NOT NULL REFERENCES works (id),
    old_score_a     INTEGER,
    new_score_a     INTEGER,
    old_score_b     INTEGER,
    new_score_b     INTEGER,
    categories_before TEXT NOT NULL,
    categories_after  TEXT NOT NULL,
    PRIMARY KEY (receipt_id, judge_id, work_a, work_b)
);
CREATE INDEX IF NOT EXISTS pair_changes_by_pair
    ON pair_changes (work_a, work_b, receipt_id);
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
    _backfill_change_baseline(conn)


def _summary_categories(conn, work_a: int, work_b: int):
    """按 work_a/work_b 顺序读汇总，返回可停催分判据里的结果类别列表。"""
    row = conn.execute(
        "SELECT payload FROM pair_summaries WHERE work_a=? AND work_b=?",
        (work_a, work_b)).fetchone()
    return possible_categories(json.loads(row["payload"]))


def _backfill_change_baseline(conn: sqlite3.Connection) -> None:
    """升级旧库：以升级时的评分与汇总作为回执 0 号起点。

    新库建库时同样写 0 号起点（起始状态为空、汇总为缺分可能）。
    只要 receipts 里已有任何行（含 0 号起点）就不再补写，避免升级重启覆盖留痕。
    整段在一个事务中完成，升级途中失败不会留下半份起点。
    """
    if conn.execute("SELECT 1 FROM receipts LIMIT 1").fetchone():
        return
    work_ids = [r["id"] for r in conn.execute("SELECT id FROM works ORDER BY id")]
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 0 号行只作起点标记与参照，不是实际报送，因此 judge_id 填 1 仅占位。
        conn.execute(
            "INSERT INTO receipts (receipt_id, judge_id, reported_at) VALUES (0, 1, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        # 起点以升级时的评分为准：先按当前评分重算全部汇总，再抄进 0 号留痕。
        for a, b in combinations(work_ids, 2):
            _upsert_pair_summary(conn, a, b)
        for a, b in combinations(work_ids, 2):
            cats = _summary_categories(conn, a, b)
            for judge_id, old_a, old_b in [
                    (r["judge_id"], r["score_a"], r["score_b"])
                    for r in _common_judge_rows(conn, a, b)]:
                conn.execute(
                    """
                    INSERT INTO pair_changes (receipt_id, judge_id, work_a, work_b,
                        old_score_a, new_score_a, old_score_b, new_score_b,
                        categories_before, categories_after)
                    VALUES (0, ?, ?, ?, ?, NULL, ?, NULL, ?, ?)
                    """,
                    (judge_id, a, b, old_a, old_b,
                     json.dumps(cats), json.dumps(cats)),
                )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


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


def recompute_pairs_for_judge(conn, judge_id: int, *, receipt_id: int | None = None,
                              old_scores: dict[int, int] | None = None,
                              new_scores: dict[int, int] | None = None):
    """重算所有以该评委为共同评委的作品对，返回作品对列表。

    调用方须已持有写事务：本函数与评分写入在同一事务中提交或回滚，
    保证换报和新汇总一起生效，失败时一起回滚。
    给了 receipt_id 时，在同一事务里把每对的结论类别变化写入 pair_changes：
    类别未变的作品对也记录（前后类别相同），追查时只挑真变了的；
    old_scores / new_scores 是换报前后该评委的报送快照（缺项不在其中）。
    """
    work_ids = [r["work_id"] for r in conn.execute(
        "SELECT work_id FROM assignments WHERE judge_id=? ORDER BY work_id", (judge_id,))]
    pairs = list(combinations(work_ids, 2))
    for a, b in pairs:
        before = _summary_categories(conn, a, b)
        _upsert_pair_summary(conn, a, b)
        if receipt_id is not None:
            after = _summary_categories(conn, a, b)
            old = old_scores or {}
            new = new_scores or {}
            conn.execute(
                """
                INSERT INTO pair_changes (receipt_id, judge_id, work_a, work_b,
                    old_score_a, new_score_a, old_score_b, new_score_b,
                    categories_before, categories_after)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (receipt_id, judge_id, a, b,
                 old.get(a), new.get(a), old.get(b), new.get(b),
                 json.dumps(before), json.dumps(after)),
            )
    return pairs


def apply_submission(conn, judge_id: int, scores: dict[int, int]):
    """在调用方的写事务里整份换报并重算：写入评分、重算汇总、留痕、发回执。

    回执号取自 AUTOINCREMENT，失败回滚时不占号、不留痕。
    返回 (回执号, 重算的作品对)。
    """
    old_scores = {r["work_id"]: r["score"] for r in conn.execute(
        "SELECT work_id, score FROM scores WHERE judge_id=?", (judge_id,))}
    conn.execute("DELETE FROM scores WHERE judge_id=?", (judge_id,))
    conn.executemany(
        "INSERT INTO scores (judge_id, work_id, score) VALUES (?, ?, ?)",
        [(judge_id, work_id, score) for work_id, score in scores.items()],
    )
    receipt_row = conn.execute(
        "INSERT INTO receipts (judge_id, reported_at) VALUES (?, ?)",
        (judge_id, datetime.now(timezone.utc).isoformat()),
    )
    receipt_id = receipt_row.lastrowid
    pairs = recompute_pairs_for_judge(
        conn, judge_id, receipt_id=receipt_id, old_scores=old_scores, new_scores=scores)
    return receipt_id, pairs


def pair_change_history(conn, work_a: int, work_b: int,
                        from_receipt: int, to_receipt: int) -> list[dict]:
    """起点之后、截至终点之间，该作品对结论类别发生改变的每次换报。

    回执按提交顺序排列；同一回执与同一作品对只会有一行（该回执就是该评委的整份换报）。
    旧分/新分是该评委在这件作品上的报送，缺项为 None。
    """
    rows = conn.execute(
        """
        SELECT pc.receipt_id, pc.judge_id, pc.old_score_a, pc.new_score_a,
               pc.old_score_b, pc.new_score_b, pc.categories_before,
               pc.categories_after, j.name AS judge_name
          FROM pair_changes pc
          JOIN judges j ON j.id = pc.judge_id
         WHERE pc.work_a = ? AND pc.work_b = ?
           AND pc.receipt_id > ? AND pc.receipt_id <= ?
         ORDER BY pc.receipt_id
        """,
        (work_a, work_b, from_receipt, to_receipt),
    ).fetchall()
    history = []
    for r in rows:
        before = json.loads(r["categories_before"])
        after = json.loads(r["categories_after"])
        if before == after:
            continue  # 类别集合没变（候选票型多寡变化不算改变结论）
        history.append({
            "receipt_id": r["receipt_id"],
            "judge_id": r["judge_id"],
            "judge_name": r["judge_name"],
            "old_score_a": r["old_score_a"],
            "new_score_a": r["new_score_a"],
            "old_score_b": r["old_score_b"],
            "new_score_b": r["new_score_b"],
            "categories_before": before,
            "categories_after": after,
        })
    return history


def latest_receipt(conn) -> int:
    """全场最新已提交回执号；只有 0 号起点（或空库）时为 0。"""
    r = conn.execute("SELECT COALESCE(MAX(receipt_id), 0) AS n FROM receipts").fetchone()
    return r["n"]
