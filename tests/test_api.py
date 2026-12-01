"""API 与存储层自测。"""
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.main import create_app
from app.summary import achievable_vote_totals, vote_options


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def put(client, judge, scores):
    return client.put(f"/judges/{judge}/scores", json={"scores": scores})


# ---------- 单票可能去向 ----------

@pytest.mark.parametrize("a,b,expected", [
    (90, 80, {"A"}),
    (80, 90, {"B"}),
    (85, 85, {"T"}),          # 同分弃权
    (0, None, {"B", "T"}),    # a=0 已最低，b 不可能更小
    (100, None, {"A", "T"}),  # a=100 已最高
    (None, 0, {"A", "T"}),
    (None, 100, {"B", "T"}),
    (50, None, {"A", "B", "T"}),
    (None, None, {"A", "B", "T"}),
])
def test_vote_options(a, b, expected):
    assert vote_options(a, b) == expected


def test_achievable_vote_totals():
    totals = achievable_vote_totals([{"A"}, {"A", "B", "T"}])
    assert totals == {(2, 0), (1, 1), (1, 0)}


# ---------- 种子数据与基础查询 ----------

def test_seed_data(client):
    works = client.get("/works").json()["works"]
    assert [w["id"] for w in works] == [1, 2, 3, 4, 5, 6]
    judges = {j["id"]: j for j in client.get("/judges").json()["judges"]}
    assert judges[1]["assigned_works"] == [1, 2, 3]
    assert judges[4]["assigned_works"] == [4, 5, 6]


def test_pairs_listing_covers_all_pairs(client):
    pairs = client.get("/pairs").json()["pairs"]
    assert len(pairs) == 15  # C(6,2)
    no_common = [p for p in pairs if p["status"] == "no_common_judge"]
    assert {(p["work_a"], p["work_b"]) for p in no_common} == {
        (1, 5), (1, 6), (2, 5), (2, 6), (3, 6)}


def test_initial_pair_all_missing(client):
    p = client.get("/pairs/1/2").json()
    assert p["status"] == "ok" and p["common_judges"] == 2
    assert p["determined"] == {"a_votes": 0, "b_votes": 0, "abstentions": 0}
    assert p["possible_outcomes"] == {
        "a_leads": [[1, 0], [2, 0]],
        "tie": [[0, 0], [1, 1]],
        "b_leads": [[0, 1], [0, 2]],
    }
    assert p["decided"] is False


# ---------- 报送 / 换报 ----------

def test_submit_partial_then_query(client):
    r = put(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    assert r.status_code == 200
    assert r.json()["missing"] == [3]
    assert r.json()["recomputed_pairs"] == [[1, 2], [1, 3], [2, 3]]
    # 评委甲 92>85 投作品1；评委乙两件全缺，票可去任一方或弃权
    p = client.get("/pairs/1/2").json()
    assert p["determined"] == {"a_votes": 1, "b_votes": 0, "abstentions": 0}
    assert p["possible_outcomes"]["a_leads"] == [[1, 0], [2, 0]]
    assert p["possible_outcomes"]["tie"] == [[1, 1]]
    assert p["possible_outcomes"]["b_leads"] == []
    assert p["decided"] is False


def test_replace_submission_overwrites_and_can_decide(client):
    put(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    put(client, 2, [{"work_id": 1, "score": 90}])  # 缺作品2、4
    # 整份换报：评委乙改报两件，作品4仍缺
    r = put(client, 2, [{"work_id": 1, "score": 90}, {"work_id": 2, "score": 95}])
    assert r.status_code == 200
    scores = client.get("/judges/2/scores").json()["scores"]
    assert scores == [
        {"work_id": 1, "score": 90},
        {"work_id": 2, "score": 95},
        {"work_id": 4, "score": None},
    ]
    # 甲投作品1、乙投作品2 → 唯一可能 1:1 平票，结果确定可停催
    p = client.get("/pairs/1/2").json()
    assert p["decided"] is True and p["certain_outcome"] == "tie"
    assert p["possible_outcomes"] == {"a_leads": [], "tie": [[1, 1]], "b_leads": []}
    decided_pairs = client.get("/pairs", params={"decided": "true"}).json()["pairs"]
    assert (1, 2) in {(x["work_a"], x["work_b"]) for x in decided_pairs}


def test_empty_submission_clears_scores(client):
    put(client, 1, [{"work_id": 1, "score": 92}])
    r = put(client, 1, [])
    assert r.status_code == 200 and r.json()["reported"] == 0
    assert all(s["score"] is None for s in client.get("/judges/1/scores").json()["scores"])


def test_orientation_flip(client):
    put(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    fwd = client.get("/pairs/1/2").json()
    rev = client.get("/pairs/2/1").json()
    assert rev["work_a"] == 2 and rev["work_b"] == 1
    assert rev["determined"]["a_votes"] == fwd["determined"]["b_votes"]
    assert rev["determined"]["b_votes"] == fwd["determined"]["a_votes"]
    swap = lambda lst: [[b, a] for a, b in lst]
    assert rev["possible_outcomes"]["a_leads"] == swap(fwd["possible_outcomes"]["b_leads"])
    assert rev["possible_outcomes"]["b_leads"] == swap(fwd["possible_outcomes"]["a_leads"])
    assert rev["possible_outcomes"]["tie"] == fwd["possible_outcomes"]["tie"]


def test_no_common_judge_notice(client):
    p = client.get("/pairs/1/5").json()
    assert p["status"] == "no_common_judge"
    assert "无法比较" in p["message"]
    rev = client.get("/pairs/5/1").json()
    assert rev["status"] == "no_common_judge"
    assert rev["work_a"] == 5 and rev["work_b"] == 1


# ---------- 入参校验：失败保留原评分与汇总 ----------

@pytest.mark.parametrize("score", [-1, 101, 12.5, "90", True])
def test_invalid_score_rejected(client, score):
    assert put(client, 1, [{"work_id": 1, "score": score}]).status_code == 422


def test_unassigned_work_rejected(client):
    assert put(client, 1, [{"work_id": 5, "score": 80}]).status_code == 422


def test_duplicate_work_rejected(client):
    r = put(client, 1, [{"work_id": 1, "score": 80}, {"work_id": 1, "score": 90}])
    assert r.status_code == 422


def test_unknown_resources(client):
    assert put(client, 99, []).status_code == 404
    assert client.get("/judges/99/scores").status_code == 404
    assert client.get("/pairs/1/99").status_code == 404
    assert client.get("/pairs/3/3").status_code == 400


def test_invalid_submission_keeps_old_data(client):
    put(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    before_scores = client.get("/judges/1/scores").json()
    before_pair = client.get("/pairs/1/2").json()
    assert put(client, 1, [{"work_id": 1, "score": 101}]).status_code == 422
    assert put(client, 1, [{"work_id": 4, "score": 50}]).status_code == 422
    assert client.get("/judges/1/scores").json() == before_scores
    assert client.get("/pairs/1/2").json() == before_pair


def test_failed_recompute_rolls_back_scores_and_summary(client, monkeypatch):
    put(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    before_scores = client.get("/judges/1/scores").json()
    before_pair = client.get("/pairs/1/2").json()

    def boom(conn, judge_id):
        raise RuntimeError("模拟重算失败")

    monkeypatch.setattr(dbmod, "recompute_pairs_for_judge", boom)
    r = put(client, 1, [{"work_id": 1, "score": 1}])
    assert r.status_code == 500
    assert client.get("/judges/1/scores").json() == before_scores
    assert client.get("/pairs/1/2").json() == before_pair


# ---------- 存储层并发语义（WAL） ----------

def test_reader_sees_old_summary_during_recompute(tmp_path):
    path = str(tmp_path / "t.db")
    writer = dbmod.connect(path)
    dbmod.init_db(writer)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (1, 1, 90)")
    writer.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (1, 2, 80)")
    dbmod.recompute_pairs_for_judge(writer, 1)
    # 写事务未提交：另一连接读到旧评分与旧汇总
    reader = dbmod.connect(path)
    old = json.loads(reader.execute(
        "SELECT payload FROM pair_summaries WHERE work_a=1 AND work_b=2"
    ).fetchone()["payload"])
    assert old["determined"] == {"a_votes": 0, "b_votes": 0, "abstentions": 0}
    assert reader.execute("SELECT COUNT(*) c FROM scores").fetchone()["c"] == 0
    writer.execute("COMMIT")
    new = json.loads(reader.execute(
        "SELECT payload FROM pair_summaries WHERE work_a=1 AND work_b=2"
    ).fetchone()["payload"])
    assert new["determined"]["a_votes"] == 1
    reader.close()
    writer.close()


def test_concurrent_writers_serialize_and_both_finish(tmp_path):
    path = str(tmp_path / "t.db")
    first = dbmod.connect(path)
    dbmod.init_db(first)
    first.execute("BEGIN IMMEDIATE")
    first.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (1, 1, 90)")
    done = []

    def other_judge():
        conn = dbmod.connect(path)  # busy_timeout 等待写锁
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (2, 1, 70)")
        conn.execute("COMMIT")
        done.append(True)
        conn.close()

    t = threading.Thread(target=other_judge)
    t.start()
    time.sleep(0.3)
    assert not done  # 第二个写者在等待，而不是报错失败
    first.execute("COMMIT")
    t.join(timeout=10)
    assert done  # 持锁释放后另一个评委的报送完成
    assert first.execute("SELECT COUNT(*) c FROM scores").fetchone()["c"] == 2
    first.close()
