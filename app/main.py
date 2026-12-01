"""展评作品对比报分系统 API。

- 评委报送 / 整份换报获派作品的 0~100 整数分，允许缺项；
- 换报与受影响作品对的汇总重算在同一事务中提交，失败则整体回滚；
- 成功报分返回递增回执号，可按作品对与起止回执号追查结论变化；
- 查询只读预先算好的汇总表，不重算。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager, contextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request

from . import db as dbmod
from .schemas import SubmissionIn
from .summary import flip_categories, flip_payload


def create_app(db_path: str | None = None) -> FastAPI:
    db_path = db_path or os.environ.get("DB_PATH", "exhibition.db")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = dbmod.connect(db_path)
        try:
            dbmod.init_db(conn)
        finally:
            conn.close()
        yield

    app = FastAPI(title="展评作品对比报分系统", version="1.0.0", lifespan=lifespan)
    app.state.db_path = db_path

    def get_conn(request: Request):
        conn = dbmod.connect(request.app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def snapshot(conn):
        """让同一响应里的多次读落在同一个已提交状态（WAL 读事务快照）。"""
        conn.execute("BEGIN")
        try:
            yield
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @app.get("/")
    def index():
        return {"service": "展评作品对比报分系统", "docs": "/docs", "health": "/health"}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/works")
    def list_works(conn=Depends(get_conn)):
        rows = conn.execute("SELECT id, name FROM works ORDER BY id").fetchall()
        return {"works": [dict(r) for r in rows]}

    @app.get("/judges")
    def list_judges(conn=Depends(get_conn)):
        rows = conn.execute("SELECT id, name FROM judges ORDER BY id").fetchall()
        judges = []
        for r in rows:
            works = [x["work_id"] for x in conn.execute(
                "SELECT work_id FROM assignments WHERE judge_id=? ORDER BY work_id",
                (r["id"],))]
            judges.append({"id": r["id"], "name": r["name"], "assigned_works": works})
        return {"judges": judges}

    @app.get("/judges/{judge_id}/scores")
    def judge_scores(judge_id: int, conn=Depends(get_conn)):
        judge = conn.execute(
            "SELECT id, name FROM judges WHERE id=?", (judge_id,)).fetchone()
        if judge is None:
            raise HTTPException(404, f"评委 {judge_id} 不存在")
        rows = conn.execute(
            """
            SELECT a.work_id, s.score
              FROM assignments a
              LEFT JOIN scores s ON s.judge_id = a.judge_id AND s.work_id = a.work_id
             WHERE a.judge_id = ?
             ORDER BY a.work_id
            """,
            (judge_id,),
        ).fetchall()
        return {
            "judge_id": judge_id,
            "scores": [{"work_id": r["work_id"], "score": r["score"]} for r in rows],
        }

    @app.put("/judges/{judge_id}/scores")
    def replace_scores(judge_id: int, body: SubmissionIn, conn=Depends(get_conn)):
        """整份换报：覆盖该评委全部旧报送；未列出的获派作品记为缺项。

        评分写入与受影响作品对的汇总重算在同一事务中完成：
        一起生效；任一步失败则整体回滚，保留原评分与原汇总。
        """
        judge = conn.execute("SELECT id FROM judges WHERE id=?", (judge_id,)).fetchone()
        if judge is None:
            raise HTTPException(404, f"评委 {judge_id} 不存在")
        assigned = {r["work_id"] for r in conn.execute(
            "SELECT work_id FROM assignments WHERE judge_id=?", (judge_id,))}
        seen = set()
        for item in body.scores:
            if item.work_id in seen:
                raise HTTPException(422, f"作品 {item.work_id} 在报送中重复")
            seen.add(item.work_id)
            if item.work_id not in assigned:
                raise HTTPException(422, f"作品 {item.work_id} 未分派给评委 {judge_id}，不能报送")
        scores = {item.work_id: item.score for item in body.scores}
        try:
            conn.execute("BEGIN IMMEDIATE")
            latest_before = dbmod.latest_receipt(conn)
            receipt_id, pairs = dbmod.apply_submission(conn, judge_id, scores)
            if receipt_id <= latest_before:  # AUTOINCREMENT 下不应发生
                raise RuntimeError("回执号未递增")
            conn.execute("COMMIT")
        except HTTPException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(500, "换报失败，已保留原评分与汇总，未发回执") from exc
        return {
            "receipt_id": receipt_id,
            "judge_id": judge_id,
            "reported": len(body.scores),
            "missing": sorted(assigned - seen),
            "recomputed_pairs": [list(p) for p in pairs],
        }

    def _pair_guard(conn, work_a: int, work_b: int):
        if work_a == work_b:
            raise HTTPException(400, "同一作品无法与自己比较")
        for w in (work_a, work_b):
            if conn.execute("SELECT 1 FROM works WHERE id=?", (w,)).fetchone() is None:
                raise HTTPException(404, f"作品 {w} 不存在")
        return sorted((work_a, work_b))

    @app.get("/pairs")
    def list_pairs(decided: bool | None = None, status: str | None = None,
                   conn=Depends(get_conn)):
        """全部作品对的汇总清单；decided=true 的即为可停催分的作品对。"""
        with snapshot(conn):
            receipt_id = dbmod.latest_receipt(conn)
            rows = conn.execute(
                "SELECT payload FROM pair_summaries ORDER BY work_a, work_b").fetchall()
            items = []
            for r in rows:
                p = json.loads(r["payload"])
                item = {
                    "work_a": p["work_a"],
                    "work_b": p["work_b"],
                    "status": p["status"],
                    "common_judges": p["common_judges"],
                    "decided": p["decided"],
                    "certain_outcome": p["certain_outcome"],
                }
                if decided is not None and item["decided"] != decided:
                    continue
                if status is not None and item["status"] != status:
                    continue
                items.append(item)
        return {"receipt_id": receipt_id, "pairs": items}

    @app.get("/pairs/{work_a}/{work_b}")
    def pair_summary(work_a: int, work_b: int, conn=Depends(get_conn)):
        """两件作品的对比汇总：各自领先 / 平票的所有可能票型。"""
        a, b = _pair_guard(conn, work_a, work_b)
        # 汇总 payload 与回执号取自同一已提交状态。
        with snapshot(conn):
            receipt_id = dbmod.latest_receipt(conn)
            row = conn.execute(
                "SELECT payload FROM pair_summaries WHERE work_a=? AND work_b=?",
                (a, b)).fetchone()
        if row is None:  # 正常不会发生：初始化已为全部作品对建档
            raise HTTPException(404, "该作品对暂无汇总")
        payload = json.loads(row["payload"])
        if (work_a, work_b) != (a, b):
            payload = flip_payload(payload)
        return {"receipt_id": receipt_id, **payload}

    @app.get("/pairs/{work_a}/{work_b}/changes")
    def pair_changes(work_a: int, work_b: int,
                     since_receipt: int = Query(0, ge=0),
                     until_receipt: int | None = Query(None, ge=0),
                     conn=Depends(get_conn)):
        """追查：起点之后、截至终点，改变该作品对可能结果集合的每次换报。

        起点（since_receipt）本身是旧状态基线，不列入；只列
        (since_receipt, until_receipt] 区间里成功提交的回执。
        起点与终点相同时为空区间；视角按请求的作品顺序；
        结论改了又改回也逐条列出。
        """
        a, b = _pair_guard(conn, work_a, work_b)
        with snapshot(conn):
            latest = dbmod.latest_receipt(conn)
            if until_receipt is None:
                until_receipt = latest
            if since_receipt > latest:
                raise HTTPException(422, f"起点回执 {since_receipt} 晚于全场最新回执 {latest}")
            if until_receipt > latest:
                raise HTTPException(422, f"终点回执 {until_receipt} 晚于全场最新回执 {latest}")
            if since_receipt > until_receipt:
                raise HTTPException(422, "起点不能晚于终点")
            history = dbmod.pair_change_history(
                conn, a, b, since_receipt, until_receipt)
        if (work_a, work_b) != (a, b):
            for h in history:
                h["categories_before"] = flip_categories(h["categories_before"])
                h["categories_after"] = flip_categories(h["categories_after"])
                h["old_score_a"], h["old_score_b"] = h["old_score_b"], h["old_score_a"]
                h["new_score_a"], h["new_score_b"] = h["new_score_b"], h["new_score_a"]
        return {
            "work_a": work_a,
            "work_b": work_b,
            "since_receipt": since_receipt,
            "until_receipt": until_receipt,
            "latest_receipt": latest,
            "changes": history,
        }

    return app


app = create_app()
