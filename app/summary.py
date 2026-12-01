"""成对作品比较的汇总计算。

规则：只统计同时获派两件的评委；高分作品得一票，同分弃权。
已报分数固定；缺分可取 0~100 范围内任一整数，因此一票可能有多种去向。
"""
from __future__ import annotations

VOTE_A = "A"  # 投给 work_a
VOTE_B = "B"  # 投给 work_b
VOTE_TIE = "T"  # 同分弃权

# 汇总里的三类可能结果，顺序固定，便于存储与展示。
OUTCOME_CATEGORIES = ("a_leads", "tie", "b_leads")


def vote_options(score_a, score_b):
    """单个评委这一票的所有可能去向，返回 {'A'/'B'/'T'} 子集。"""
    if score_a is not None and score_b is not None:
        if score_a > score_b:
            return {VOTE_A}
        if score_a < score_b:
            return {VOTE_B}
        return {VOTE_TIE}
    a_lo, a_hi = (score_a, score_a) if score_a is not None else (0, 100)
    b_lo, b_hi = (score_b, score_b) if score_b is not None else (0, 100)
    options = set()
    if a_hi > b_lo:  # 存在整数组合使 a > b
        options.add(VOTE_A)
    if a_lo < b_hi:  # 存在整数组合使 a < b
        options.add(VOTE_B)
    if max(a_lo, b_lo) <= min(a_hi, b_hi):  # 存在整数组合使 a == b
        options.add(VOTE_TIE)
    return options


def achievable_vote_totals(options_per_judge):
    """所有可达的 (a 得票, b 得票) 组合。各评委的票相互独立，逐人做集合 DP。"""
    states = {(0, 0)}
    for options in options_per_judge:
        nxt = set()
        for a_votes, b_votes in states:
            if VOTE_A in options:
                nxt.add((a_votes + 1, b_votes))
            if VOTE_B in options:
                nxt.add((a_votes, b_votes + 1))
            if VOTE_TIE in options:
                nxt.add((a_votes, b_votes))
        states = nxt
    return states


def build_payload(work_a, work_b, judge_rows):
    """生成一对作品的汇总 payload。

    judge_rows: [(judge_id, score_a|None, score_b|None), ...]，仅含共同评委。
    """
    base = {"work_a": work_a, "work_b": work_b, "common_judges": len(judge_rows)}
    if not judge_rows:
        return {
            **base,
            "status": "no_common_judge",
            "message": "没有评委同时获派这两件作品，无法比较",
            "decided": False,
            "certain_outcome": None,
            "possible_outcomes": {"a_leads": [], "tie": [], "b_leads": []},
        }
    determined = {"a_votes": 0, "b_votes": 0, "abstentions": 0}
    options_list = []
    missing_scores = 0
    for _judge_id, score_a, score_b in judge_rows:
        options = vote_options(score_a, score_b)
        options_list.append(options)
        missing_scores += (score_a is None) + (score_b is None)
        if options == {VOTE_A}:
            determined["a_votes"] += 1
        elif options == {VOTE_B}:
            determined["b_votes"] += 1
        elif options == {VOTE_TIE}:
            determined["abstentions"] += 1
    totals = achievable_vote_totals(options_list)
    a_leads = sorted([list(t) for t in totals if t[0] > t[1]])
    tie = sorted([list(t) for t in totals if t[0] == t[1]])
    b_leads = sorted([list(t) for t in totals if t[0] < t[1]])
    nonempty = [g for g in (a_leads, tie, b_leads) if g]
    decided = len(nonempty) == 1
    certain = None
    if decided:
        certain = "a_leads" if a_leads else "tie" if tie else "b_leads"
    return {
        **base,
        "status": "ok",
        "missing_scores": missing_scores,
        "determined": determined,
        "possible_outcomes": {"a_leads": a_leads, "tie": tie, "b_leads": b_leads},
        "decided": decided,
        "certain_outcome": certain,
        "message": "结果已确定，可停止催分" if decided else "结果受缺分影响，仍需催分",
    }


def possible_categories(payload):
    """汇总里当前仍可能出现的结果类别，按固定顺序返回（空列表表示无法比较）。

    追查只比较这一集合：每类候选票型的多寡不单独算一次结论变化。
    """
    return [c for c in OUTCOME_CATEGORIES if payload["possible_outcomes"].get(c)]


def flip_categories(categories):
    """把结果类别换成相反视角：a 领先 <-> b 领先，平票不变。"""
    swap = {"a_leads": "b_leads", "b_leads": "a_leads", "tie": "tie"}
    return [swap[c] for c in categories]


def flip_payload(payload):
    """把汇总换成 (work_b, work_a) 视角。"""
    flipped = dict(payload)
    flipped["work_a"], flipped["work_b"] = payload["work_b"], payload["work_a"]
    if payload["status"] != "ok":
        return flipped
    det = payload["determined"]
    flipped["determined"] = {
        "a_votes": det["b_votes"],
        "b_votes": det["a_votes"],
        "abstentions": det["abstentions"],
    }
    po = payload["possible_outcomes"]
    flipped["possible_outcomes"] = {
        "a_leads": [[b, a] for a, b in po["b_leads"]],
        "tie": [list(t) for t in po["tie"]],
        "b_leads": [[b, a] for a, b in po["a_leads"]],
    }
    certain = payload["certain_outcome"]
    flipped["certain_outcome"] = {"a_leads": "b_leads", "b_leads": "a_leads"}.get(certain, certain)
    return flipped
