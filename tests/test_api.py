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


def receipt_of(client, judge, scores):
    r = put(client, judge, scores)
    assert r.status_code == 200, r.text
    return r.json()["receipt_id"]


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


# ---------- 回执号 ----------

def test_receipt_increases_per_successful_submission(client):
    ids = [
        receipt_of(client, 1, [{"work_id": 1, "score": 90}]),
        receipt_of(client, 2, [{"work_id": 1, "score": 80}]),
        receipt_of(client, 1, [{"work_id": 1, "score": 70}]),
    ]
    assert ids == sorted(ids) and len(set(ids)) == 3
    assert ids[0] >= 1  # 0 号是建库/升级起点


def test_failed_submission_issues_no_receipt_and_no_trace(client):
    base = receipt_of(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    before_scores = client.get("/judges/1/scores").json()
    before_pair = client.get("/pairs/1/2").json()
    assert put(client, 1, [{"work_id": 1, "score": 101}]).status_code == 422
    assert put(client, 1, [{"work_id": 5, "score": 80}]).status_code == 422
    after = receipt_of(client, 2, [{"work_id": 1, "score": 95}])
    assert after == base + 1  # 失败报文没有消耗回执号
    assert client.get("/judges/1/scores").json() == before_scores
    assert client.get("/pairs/1/2").json()["determined"] == before_pair["determined"]
    changes = client.get(
        "/pairs/1/2/changes", params={"since_receipt": base, "until_receipt": after}).json()
    assert changes["changes"] == []  # 乙只报作品1，类别集合未变


def test_failed_recompute_issues_no_receipt_or_trace(client, monkeypatch):
    base = receipt_of(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    detail = client.get("/pairs/1/2").json()

    def boom(conn, judge_id, **kwargs):
        raise RuntimeError("模拟重算失败")

    monkeypatch.setattr(dbmod, "recompute_pairs_for_judge", boom)
    assert put(client, 1, [{"work_id": 1, "score": 1}]).status_code == 500
    monkeypatch.undo()
    nxt = receipt_of(client, 3, [{"work_id": 3, "score": 60}])
    assert nxt == base + 1
    assert client.get("/pairs/1/2").json()["receipt_id"] == nxt
    assert client.get("/pairs/1/2").json()["determined"] == detail["determined"]
    # 失败的那次换报没有留痕，也不占号
    hist = client.get(
        "/pairs/1/2/changes", params={"since_receipt": base}).json()["changes"]
    assert hist == []  # 评委丙与作品 1/2 无关，也没有失败换报的痕迹


def test_pair_detail_receipt_matches_latest_commit(client):
    assert client.get("/pairs/1/2").json()["receipt_id"] == 0
    latest = receipt_of(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    assert client.get("/pairs/1/2").json()["receipt_id"] == latest
    latest = receipt_of(client, 3, [{"work_id": 3, "score": 88}])
    # 评委丙不涉作品 1/2：其回执仍是全场最新号
    assert client.get("/pairs/1/2").json()["receipt_id"] == latest
    assert client.get("/pairs").json()["receipt_id"] == latest


# ---------- 追查结论变化（初始状态 [a_leads,tie,b_leads] 起） ----------

def _setup_pair(client):
    """(1,2) 由评委甲、乙共同评审，按已知序列报送，返回各回执号。"""
    ids = {}
    ids["r1"] = receipt_of(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    ids["r2"] = receipt_of(client, 2, [{"work_id": 1, "score": 90}])  # 无变化
    ids["r3"] = receipt_of(client, 2, [{"work_id": 1, "score": 90}, {"work_id": 2, "score": 95}])
    ids["r4"] = receipt_of(client, 2, [{"work_id": 1, "score": 96}, {"work_id": 2, "score": 95}])
    return ids


def test_trace_lists_only_changed_outcomes_in_order(client):
    ids = _setup_pair(client)
    body = client.get(
        "/pairs/1/2/changes",
        params={"since_receipt": ids["r1"], "until_receipt": ids["r4"]}).json()
    assert [c["receipt_id"] for c in body["changes"]] == [ids["r3"], ids["r4"]]
    by_id = {c["receipt_id"]: c for c in body["changes"]}
    r3 = by_id[ids["r3"]]
    assert r3["judge_id"] == 2 and r3["judge_name"] == "评委乙"
    assert (r3["old_score_a"], r3["old_score_b"]) == (90, None)
    assert (r3["new_score_a"], r3["new_score_b"]) == (90, 95)
    assert r3["categories_before"] == ["a_leads", "tie"]
    assert r3["categories_after"] == ["tie"]
    r4 = by_id[ids["r4"]]
    assert (r4["old_score_a"], r4["new_score_a"]) == (90, 96)
    assert (r4["old_score_b"], r4["new_score_b"]) == (95, 95)
    assert r4["categories_before"] == ["tie"]
    assert r4["categories_after"] == ["a_leads"]


def test_trace_includes_judge_who_first_moved_the_pair(client):
    ids = _setup_pair(client)
    body = client.get("/pairs/1/2/changes", params={"since_receipt": 0}).json()
    first = body["changes"][0]
    assert first["receipt_id"] == ids["r1"] and first["judge_id"] == 1
    assert (first["old_score_a"], first["old_score_b"]) == (None, None)
    assert (first["new_score_a"], first["new_score_b"]) == (92, 85)
    assert first["categories_before"] == ["a_leads", "tie", "b_leads"]
    assert first["categories_after"] == ["a_leads", "tie"]


def test_trace_lists_flip_and_flip_back(client):
    ids = _setup_pair(client)
    r5 = receipt_of(client, 1, [{"work_id": 1, "score": 80}, {"work_id": 2, "score": 100}])
    assert client.get("/pairs/1/2").json()["certain_outcome"] == "tie"
    r6 = receipt_of(client, 1, [{"work_id": 1, "score": 100}, {"work_id": 2, "score": 80}])
    assert client.get("/pairs/1/2").json()["certain_outcome"] == "a_leads"
    body = client.get("/pairs/1/2/changes", params={"since_receipt": 0}).json()
    seq = [(c["receipt_id"], c["judge_id"], c["categories_before"], c["categories_after"])
           for c in body["changes"]]
    assert seq == [
        (ids["r1"], 1, ["a_leads", "tie", "b_leads"], ["a_leads", "tie"]),
        (ids["r3"], 2, ["a_leads", "tie"], ["tie"]),
        (ids["r4"], 2, ["tie"], ["a_leads"]),
        (r5, 1, ["a_leads"], ["tie"]),
        (r6, 1, ["tie"], ["a_leads"]),  # 改了又改回也要列
    ]


def test_trace_range_and_orientation(client):
    ids = _setup_pair(client)
    r5 = receipt_of(client, 1, [{"work_id": 1, "score": 80}, {"work_id": 2, "score": 100}])
    r6 = receipt_of(client, 1, [{"work_id": 1, "score": 100}, {"work_id": 2, "score": 80}])
    bounded = client.get(
        "/pairs/1/2/changes",
        params={"since_receipt": ids["r1"], "until_receipt": ids["r3"]}).json()
    assert [c["receipt_id"] for c in bounded["changes"]] == [ids["r3"]]  # 起点排他、终点含
    full = client.get("/pairs/1/2/changes", params={"since_receipt": ids["r1"]}).json()
    assert [c["receipt_id"] for c in full["changes"]] == [ids["r3"], ids["r4"], r5, r6]
    assert full["until_receipt"] == r6 and full["latest_receipt"] == r6
    rev = client.get("/pairs/2/1/changes", params={"since_receipt": ids["r1"]}).json()
    assert rev["work_a"] == 2 and rev["work_b"] == 1
    assert [c["receipt_id"] for c in rev["changes"]] == [c["receipt_id"] for c in full["changes"]]
    swap = {"a_leads": "b_leads", "b_leads": "a_leads", "tie": "tie"}
    for f, r in zip(full["changes"], rev["changes"]):
        assert r["judge_id"] == f["judge_id"]
        assert r["categories_before"] == [swap[c] for c in f["categories_before"]]
        assert r["categories_after"] == [swap[c] for c in f["categories_after"]]
        assert (r["old_score_a"], r["old_score_b"]) == (f["old_score_b"], f["old_score_a"])
        assert (r["new_score_a"], r["new_score_b"]) == (f["new_score_b"], f["new_score_a"])


def test_trace_defaults_and_validation(client):
    assert client.get("/pairs/1/2").json()["receipt_id"] == 0  # 建库起点
    empty = client.get("/pairs/1/2/changes").json()
    assert empty["changes"] == [] and empty["latest_receipt"] == 0
    assert client.get("/pairs/1/2/changes",
                      params={"since_receipt": 0, "until_receipt": 0}).json()["changes"] == []
    r = receipt_of(client, 1, [{"work_id": 1, "score": 90}])
    body = client.get("/pairs/1/2/changes").json()
    assert body["since_receipt"] == 0 and body["until_receipt"] == r
    assert body["latest_receipt"] == r
    assert client.get("/pairs/1/2/changes").status_code == 200
    assert client.get("/pairs/1/2/changes",
                      params={"since_receipt": -1}).status_code == 422
    assert client.get("/pairs/1/2/changes",
                      params={"since_receipt": r + 1}).status_code == 422
    assert client.get("/pairs/1/2/changes",
                      params={"since_receipt": r + 1, "until_receipt": r}).status_code == 422
    assert client.get("/pairs/1/9/changes").status_code == 404
    assert client.get("/pairs/3/3/changes").status_code == 400


def test_trace_no_common_judge_is_empty(client):
    body = client.get("/pairs/1/5/changes").json()
    assert body["changes"] == [] and body["latest_receipt"] == 0


# ---------- 升级旧库：以升级时评分作 0 号起点 ----------

LEGACY_SCHEMA = """
CREATE TABLE works (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE judges (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE assignments (judge_id INTEGER NOT NULL, work_id INTEGER NOT NULL,
    PRIMARY KEY (judge_id, work_id));
CREATE TABLE scores (judge_id INTEGER NOT NULL, work_id INTEGER NOT NULL,
    score INTEGER NOT NULL CHECK (score BETWEEN 0 AND 100),
    PRIMARY KEY (judge_id, work_id));
CREATE TABLE pair_summaries (work_a INTEGER NOT NULL, work_b INTEGER NOT NULL,
    payload TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY (work_a, work_b));
"""


def test_upgrade_legacy_db_uses_current_scores_as_receipt_zero(tmp_path):
    path = str(tmp_path / "legacy.db")
    legacy = dbmod.connect(path)
    legacy.executescript(LEGACY_SCHEMA)
    legacy.executemany("INSERT INTO works (id, name) VALUES (?, ?)", dbmod.SEED_WORKS)
    legacy.executemany("INSERT INTO judges (id, name) VALUES (?, ?)", dbmod.SEED_JUDGES)
    legacy.executemany(
        "INSERT INTO assignments (judge_id, work_id) VALUES (?, ?)", dbmod.SEED_ASSIGNMENTS)
    # 旧库在升级前已有的报送：甲 92/85，乙只报了作品1=90
    legacy.executemany(
        "INSERT INTO scores (judge_id, work_id, score) VALUES (?, ?, ?)",
        [(1, 1, 92), (1, 2, 85), (2, 1, 90)])
    legacy.close()

    app = create_app(path)
    with TestClient(app) as client:
        detail = client.get("/pairs/1/2").json()
        assert detail["receipt_id"] == 0  # 尚无新回执，最新就是起点 0
        assert detail["possible_outcomes"]["a_leads"] == [[1, 0], [2, 0]]
        assert detail["possible_outcomes"]["b_leads"] == []  # 与升级时评分一致
        # 升级时旧分不算一次"换报"：起点后无变化
        assert client.get("/pairs/1/2/changes").json()["changes"] == []
        r1 = receipt_of(client, 2, [{"work_id": 1, "score": 90}, {"work_id": 2, "score": 95}])
        hist = client.get("/pairs/1/2/changes", params={"since_receipt": 0}).json()
        assert [c["receipt_id"] for c in hist["changes"]] == [r1]
        c = hist["changes"][0]
        assert c["judge_id"] == 2
        assert (c["old_score_a"], c["old_score_b"]) == (90, None)  # 原分取自升级时评分
        assert (c["new_score_a"], c["new_score_b"]) == (90, 95)
        assert c["categories_before"] == ["a_leads", "tie"]
        assert c["categories_after"] == ["tie"]
        # 升级后再次启动不会覆盖起点留痕
        raw = dbmod.connect(path)
        dbmod.init_db(raw)
        raw.close()
        assert client.get("/pairs/1/2/changes", params={"since_receipt": 0}).json()[
            "changes"][0]["receipt_id"] == r1
        # 旧分成为起点：追查从 0 号开始不会把旧分当成换报
        zero_rows = client.get("/pairs/1/2/changes", params={"since_receipt": 0}).json()
        assert all(x["receipt_id"] > 0 for x in zero_rows["changes"])


def test_legacy_upgrade_baseline_is_atomic(tmp_path, monkeypatch):
    """升级写 0 号起点途中失败：整体回滚，下次启动可重来，不留半份起点/回执。"""
    path = str(tmp_path / "legacy.db")
    legacy = dbmod.connect(path)
    legacy.executescript(LEGACY_SCHEMA)
    legacy.executemany("INSERT INTO works (id, name) VALUES (?, ?)", dbmod.SEED_WORKS)
    legacy.executemany("INSERT INTO judges (id, name) VALUES (?, ?)", dbmod.SEED_JUDGES)
    legacy.executemany(
        "INSERT INTO assignments (judge_id, work_id) VALUES (?, ?)", dbmod.SEED_ASSIGNMENTS)
    legacy.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (1, 1, 92)")
    legacy.close()

    calls = {"n": 0}
    original = dbmod._summary_categories

    def boom(conn, a, b):
        calls["n"] += 1
        if calls["n"] > 5:  # 起点留痕循环中途才失败
            raise RuntimeError("起点写到一半失败")
        return original(conn, a, b)

    monkeypatch.setattr(dbmod, "_summary_categories", boom)
    conn = dbmod.connect(path)
    with pytest.raises(RuntimeError):
        dbmod.init_db(conn)
    monkeypatch.undo()
    # 失败后：没有留下 0 号回执，也没有留痕
    assert conn.execute("SELECT COUNT(*) c FROM receipts").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM pair_changes").fetchone()["c"] == 0
    # 重试成功，起点完整
    dbmod.init_db(conn)
    assert conn.execute(
        "SELECT COUNT(*) c FROM receipts WHERE receipt_id=0").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM pair_changes WHERE receipt_id=0").fetchone()["c"] > 0
    conn.close()


# ---------- 追查期间仍可报分 ----------

def test_reader_snapshot_does_not_block_writers(tmp_path):
    path = str(tmp_path / "t.db")
    writer = dbmod.connect(path)
    dbmod.init_db(writer)
    reader = dbmod.connect(path)
    reader.execute("BEGIN")  # 模拟追查读请求持有快照
    reader.execute("SELECT payload FROM pair_summaries WHERE work_a=1 AND work_b=2").fetchone()
    done = []

    def other_judge():
        conn = dbmod.connect(path)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO receipts (judge_id, reported_at) VALUES (2, 'x')")
        conn.execute("INSERT INTO scores (judge_id, work_id, score) VALUES (2, 1, 70)")
        conn.execute("COMMIT")
        done.append(True)
        conn.close()

    t = threading.Thread(target=other_judge)
    t.start()
    t.join(timeout=10)
    assert done  # 追查的读快照未阻塞别的评委报送
    assert not t.is_alive()
    reader.execute("COMMIT")
    reader.close()
    writer.close()


def test_trace_in_progress_does_not_block_judge_submission(client, monkeypatch):
    """追查请求持有读快照期间，另一评委的整份换报仍能完成（WAL）。"""
    original = dbmod.pair_change_history

    def slow_history(*args, **kwargs):
        time.sleep(0.5)  # 模拟追查在读快照里算了一段时间
        return original(*args, **kwargs)

    monkeypatch.setattr(dbmod, "pair_change_history", slow_history)
    receipt_of(client, 1, [{"work_id": 1, "score": 92}, {"work_id": 2, "score": 85}])
    results = {}

    def trace():
        results["trace"] = client.get("/pairs/1/2/changes", params={"since_receipt": 1})

    def report():
        results["report"] = put(client, 3, [{"work_id": 3, "score": 88}])

    t1 = threading.Thread(target=trace)
    t2 = threading.Thread(target=report)
    t1.start()
    time.sleep(0.2)  # 让追查先进入慢路径
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not t1.is_alive() and not t2.is_alive()
    assert results["trace"].status_code == 200
    assert results["report"].status_code == 200
    assert client.get("/judges/3/scores").json()["scores"][0]["score"] == 88


def test_concurrent_submissions_get_distinct_receipts(client):
    """两个评委并发整份换报：号互不重复且递增，两条留痕都按各自回执可查。"""
    results = {}

    def report(judge, scores):
        results[judge] = put(client, judge, scores)

    threads = [
        threading.Thread(target=report, args=(1, [{"work_id": 1, "score": 92},
                                                  {"work_id": 2, "score": 85}])),
        threading.Thread(target=report, args=(2, [{"work_id": 1, "score": 90},
                                                  {"work_id": 2, "score": 95}])),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    ids = sorted(r.json()["receipt_id"] for r in results.values())
    assert len(set(ids)) == 2 and ids[1] == ids[0] + 1
    assert min(ids) >= 1
    # 两个回执都已提交：查追查区间能看见两行（(1,2) 结论从三种可能收窄）
    body = client.get("/pairs/1/2/changes",
                      params={"since_receipt": 0, "until_receipt": max(ids)}).json()
    assert sorted(c["receipt_id"] for c in body["changes"]) == ids
    assert client.get("/pairs/1/2").json()["receipt_id"] == max(ids)
