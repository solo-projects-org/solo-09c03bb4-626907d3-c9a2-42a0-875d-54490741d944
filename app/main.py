"""展评作品对比报分系统 API。

- 评委报送 / 整份换报获派作品的 0~100 整数分，允许缺项；
- 换报与受影响作品对的汇总重算在同一事务中提交，失败则整体回滚；
- 查询只读预先算好的汇总表，不重算。
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request

from . import db as dbmod
from .schemas import SubmissionIn
from .summary import flip_payload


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
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM scores WHERE judge_id=?", (judge_id,))
            conn.executemany(
                "INSERT INTO scores (judge_id, work_id, score) VALUES (?, ?, ?)",
                [(judge_id, it.work_id, it.score) for it in body.scores],
            )
            pairs = dbmod.recompute_pairs_for_judge(conn, judge_id)
            conn.execute("COMMIT")
        except HTTPException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        except Exception as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise HTTPException(500, "换报失败，已保留原评分与汇总") from exc
        return {
            "judge_id": judge_id,
            "reported": len(body.scores),
            "missing": sorted(assigned - seen),
            "recomputed_pairs": [list(p) for p in pairs],
        }

    @app.get("/pairs")
    def list_pairs(decided: bool | None = None, status: str | None = None,
                   conn=Depends(get_conn)):
        """全部作品对的汇总清单；decided=true 的即为可停催分的作品对。"""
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
        return {"pairs": items}

    @app.get("/pairs/{work_a}/{work_b}")
    def pair_summary(work_a: int, work_b: int, conn=Depends(get_conn)):
        """两件作品的对比汇总：各自领先 / 平票的所有可能票型。"""
        if work_a == work_b:
            raise HTTPException(400, "同一作品无法与自己比较")
        for w in (work_a, work_b):
            if conn.execute("SELECT 1 FROM works WHERE id=?", (w,)).fetchone() is None:
                raise HTTPException(404, f"作品 {w} 不存在")
        a, b = sorted((work_a, work_b))
        row = conn.execute(
            "SELECT payload FROM pair_summaries WHERE work_a=? AND work_b=?",
            (a, b)).fetchone()
        if row is None:  # 正常不会发生：初始化已为全部作品对建档
            raise HTTPException(404, "该作品对暂无汇总")
        payload = json.loads(row["payload"])
        if (work_a, work_b) != (a, b):
            payload = flip_payload(payload)
        return payload

    return app


app = create_app()
