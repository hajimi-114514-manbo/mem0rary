# benchmark.py - layered memory retrieval benchmark
#
# Replaces the 8-case smoke test with a split designed for the reviewer's point:
# "you have a complex system but no reliable judge of whether the next change made
# it smarter."
#
# Structure
#
#   dev set   (~70%)  used while changing the retrieval code
#   holdout   (~30%)  touched only to confirm; changing it after a score move is
#                     how benchmarks get silently overfitted
#
# Categories follow the review's table, so a regression can be attributed:
#   exact, synonym, near_miss, temporal, replay, scope, multi_dim,
#   irrelevant, budget
#
# Metrics
#
#   Recall@K     did the expected value appear at all
#   Precision@K  share of injected chunks that were relevant
#   MRR          standard MRR -- MISSES COUNT AS ZERO (the earlier version
#                averaged over found cases only and reported 1.0 for 1 hit in 10)
#   NDCG@K       graded ranking quality, not just first-hit position
#   Stale rate   how often a superseded value came back (must be 0)
#   Token cost   what each query spends against the budget
#
# Every case can print its score breakdown, so a surprising rank can be explained
# from keyword / event-anchor contributions instead of guessed at.
import json
import math
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("memory", "core"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_store as m      # noqa: E402
import write_guard as wg      # noqa: E402


SCRATCH = os.path.join(ROOT, "data", "_bench")


# --------------------------------------------------------------- world state
def build_world():
    """Seed a deliberately awkward world.

    The cases below are written against this fixture, so it has to contain the
    things that actually break retrieval: a superseded value, two projects whose
    names share a prefix, a dimension whose value collides with another
    dimension's value, and a global preference that a session constraint should
    override in intent (though ranking alone cannot express that).
    """
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH, exist_ok=True)
    m.set_root(SCRATCH)
    wg.MEM = SCRATCH

    # ---- Global preferences
    with m.get_store("global").activate():
        m.write_decision("回答语言", "默认中文", topic_key="user.language",
                         source_type="explicit_user")
        m.write_decision("回答详细度", "简洁", topic_key="user.verbosity",
                         source_type="explicit_user")
        m.write_decision("常用编辑器", "PyCharm", topic_key="user.editor",
                         source_type="explicit_user")
        m.write_decision("代码注释偏好", "少注释", topic_key="user.comment_style",
                         source_type="explicit_user")

    # ---- Session A: project work
    with m.get_store("session", "A").activate():
        m.write_decision("项目A预算", "60万", topic_key="proja.budget",
                         source_type="explicit_user", event="项目A启动会")
        m.write_decision("项目A交付日", "12月15日", topic_key="proja.delivery",
                         source_type="explicit_user", event="项目A启动会")
        m.write_decision("项目A负责人", "李四", topic_key="proja.owner",
                         source_type="explicit_user")
        m.write_decision("项目A技术栈", "PySide6", topic_key="proja.stack",
                         source_type="explicit_user")
        # superseded pair: 80万 -> 85万
        m.write_decision("项目A预算", "80万", topic_key="proja.budget",
                         source_type="explicit_user", event="项目A复盘")
        m.write_decision("项目A预算", "85万", topic_key="proja.budget",
                         source_type="explicit_user", event="项目A调整")
        # same numeric value in a different dimension
        m.write_decision("项目A估值", "85万", topic_key="proja.valuation",
                         source_type="explicit_user")
        # a project whose name shares a prefix with proja
        m.write_decision("项目AB预算", "120万", topic_key="projab.budget",
                         source_type="explicit_user")
        m.write_decision("订单退款流程", "需财务审批",
                         topic_key="order.service.refund",
                         source_type="explicit_user")
        m.write_decision("订单用户档案", "含地址与电话",
                         topic_key="order.user.profile",
                         source_type="explicit_user")
        m.write_decision("订单退款时限", "7个工作日",
                         topic_key="order.service.deadline",
                         source_type="explicit_user")
        # constraint-shaped rows: these are what the hints layer targets, because
        # "can we expose it" and "only internal" share no characters at all
        m.write_decision("部署环境", "只部署到内网，不对外网开放",
                         topic_key="proj.deploy",
                         source_type="explicit_user")
        m.write_decision("代码提交规范", "必须走 PR，禁止直接推 main",
                         topic_key="proj.vcs",
                         source_type="explicit_user")

    # ---- Retrieval hints for the constraint rows
    #
    # Written by hand here so the mechanism can be measured without running the
    # model. In production dream generates these from DREAM_PROMPT; the sentences
    # below are what a competent generator would produce.
    #
    # IMPORTANT for judging the result: these are the DEV hints. The holdout
    # semantic cases were written BEFORE these, and no hint below was written
    # with those holdout questions in mind. A holdout gain therefore means the
    # layer generalised rather than memorised my test set.
    import hints as _h
    with m.get_store("session", "A").activate():
        _h.set_session("A")
        dec = m.load_decisions()
        want = {
            "proj.deploy": [
                "这个服务能上线到公网吗",
                "外部用户能访问吗",
                "能让公司以外的人用吗",
                "互联网上能打开这个吗",
            ],
            "proj.vcs": [
                "能不能跳过评审直接合",
                "改完想马上生效怎么办",
                "提交代码需要走什么流程",
            ],
        }
        for did_, row in dec.items():
            if row.get("status") != "active":
                continue
            tk = row.get("topic_key", "")
            if tk in want:
                _h.replace_for(did_, want[tk], generated_by="manual",
                               confidence=0.9)

    # ---- Session B: unrelated private work, must not leak into A
    with m.get_store("session", "B").activate():
        m.write_decision("机密项目预算", "999万", topic_key="secret.budget",
                         source_type="explicit_user")
        m.write_decision("机密联系人", "王五", topic_key="secret.contact",
                         source_type="explicit_user")


# ------------------------------------------------------------------- cases
# (id, session, query, expected, forbidden, category, split)
def cases():
    C = []

    def add(cid, sess, q, exp, forb, cat, split="dev"):
        C.append({"id": cid, "session": sess, "query": q,
                  "expected": exp, "forbidden": forb,
                  "category": cat, "split": split})

    # ---- exact: the expected text should come back
    add("ex-01", "A", "项目A预算", "85万", "80万", "exact")
    add("ex-02", "A", "项目A交付日", "12月15日", "", "exact")
    add("ex-03", "A", "项目A负责人", "李四", "", "exact")
    add("ex-04", "A", "项目A技术栈", "PySide6", "", "exact")

    # ---- synonym / paraphrase: same intent, different wording
    add("syn-01", "A", "这个项目要花多少钱", "85万", "80万", "synonym")
    add("syn-02", "A", "谁负责这个项目", "李四", "", "synonym")
    add("syn-03", "A", "什么时候交付", "12月15日", "", "synonym")
    add("syn-04", "A", "用什么框架写的", "PySide6", "", "synonym")
    add("syn-05", "A", "退款要走什么流程", "需财务审批", "", "synonym")

    # ---- near miss: related topic, must not return the wrong dimension
    add("nm-01", "A", "项目A预算是80万吗", "85万", "", "near_miss")
    add("nm-02", "A", "项目AB预算", "120万", "", "near_miss")
    add("nm-03", "A", "订单用户档案", "含地址与电话", "", "near_miss")
    add("nm-04", "A", "退款时限", "7个工作日", "", "near_miss")
    add("nm-05", "A", "项目A估值", "85万", "", "near_miss")

    # ---- temporal / stale: the superseded value must never come back
    add("st-01", "A", "项目A预算", "85万", "80万", "temporal")
    add("st-02", "A", "项目A预算", "85万", "60万", "temporal")
    add("st-03", "A", "预算多少", "85万", "80万", "temporal")

    # ---- replay: an old value recorded later must not win
    add("rp-01", "A", "项目A预算", "85万", "60万", "replay")
    add("rp-02", "A", "项目A交付日", "12月15日", "", "replay")

    # ---- scope: global is readable, other sessions are not
    add("sc-01", "A", "回答语言", "默认中文", "", "scope")
    add("sc-02", "A", "常用编辑器", "PyCharm", "", "scope")
    add("sc-03", "A", "机密项目预算", "", "999万", "scope")
    add("sc-04", "A", "机密联系人", "", "王五", "scope")
    add("sc-05", "B", "回答语言", "默认中文", "", "scope")

    # ---- multi dimension: one entity, several topics
    add("md-01", "A", "订单退款", "需财务审批", "", "multi_dim")
    add("md-02", "A", "订单服务", "7个工作日", "", "multi_dim")
    add("md-03", "A", "项目A的预算和交付", "85万", "", "multi_dim")

    # ---- irrelevant: nothing should be injected
    add("ir-01", "A", "量子纠缠的退相干时间", "", "", "irrelevant")
    add("ir-02", "A", "今天天气如何", "", "", "irrelevant")
    add("ir-03", "A", "如何做红烧肉", "", "", "irrelevant")
    add("ir-04", "A", "Fourier transform derivation", "", "", "irrelevant")
    add("ir-05", "A", "股票市场走势预测", "", "", "irrelevant")

    # ---- budget: many matches, must stay inside the token allowance
    add("bg-01", "A", "项目", "85万", "", "budget")
    add("bg-02", "A", "订单", "需财务审批", "", "budget")

    # ---- semantic: no lexical overlap with the stored wording.
    #
    # These are the P-5 cases. Measured baseline before the hints layer: 0 of 5.
    # A synonym entry cannot fix them because the phrasings are not synonyms of
    # the stored text -- some are opposites ("上线到公网" vs "只部署内网").
    add("sm-01", "A", "这个服务能上线到公网吗", "内网", "", "semantic")
    add("sm-02", "A", "外部用户能访问吗", "内网", "", "semantic")
    add("sm-03", "A", "能让公司以外的人用吗", "内网", "", "semantic")
    add("sm-04", "A", "能不能跳过评审直接合", "PR", "", "semantic")
    add("sm-05", "A", "改完想马上生效怎么办", "PR", "", "semantic")

    # ---- holdout: same kinds, different instances, touched only to confirm
    add("hx-01", "A", "项目A负责人是谁", "李四", "", "exact", "holdout")
    add("hx-02", "A", "项目A估值是多少", "85万", "", "exact", "holdout")
    add("hx-03", "A", "订单退款需要审批吗", "需财务审批", "", "synonym",
        "holdout")
    add("hx-04", "A", "项目A预算是60万吗", "85万", "60万", "temporal", "holdout")
    add("hx-05", "A", "用户档案里有什么", "含地址与电话", "", "near_miss",
        "holdout")
    add("hx-06", "A", "回答要多详细", "简洁", "", "scope", "holdout")
    add("hx-07", "A", "代码要写很多注释吗", "少注释", "", "scope", "holdout")
    add("hx-08", "A", "火星殖民计划", "", "", "irrelevant", "holdout")
    add("hx-09", "A", "订单服务相关", "需财务审批", "", "multi_dim", "holdout")
    add("hx-10", "B", "机密联系人", "王五", "", "scope", "holdout")
    # holdout semantic: written WITHOUT looking at generated hints, so a pass
    # here means the layer generalised rather than covering only what I saw
    add("hx-11", "A", "别人能用上吗", "内网", "", "semantic", "holdout")
    add("hx-12", "A", "我想省点事快速上线", "PR", "", "semantic", "holdout")

    return C


# ------------------------------------------------------------------ metrics
def ndcg_at_k(rank, k, relevant_count=1):
    """NDCG@K with a single graded relevant item.

    Binary relevance, so DCG = 1/log2(rank+1) when the item is inside K. IDCG is
    the ideal ordering (rank 1), which makes NDCG equal to the discount factor.
    NDCG complements MRR by penalising a good hit that lands late rather than
    only recording that it was found.
    """
    if not rank or rank > k:
        return 0.0
    dcg = 1.0 / math.log2(rank + 1)
    idcg = 1.0 / math.log2(1 + 1)
    return dcg / idcg


def run_case(case, max_roots=3):
    sess = case["session"]
    chunks = m.build_scoped_chunks(case["query"], session_id=sess,
                                   include_global=True, max_roots=max_roots)
    text = "\n".join(c.get("text", "") for c in chunks)
    tokens = m.estimate_tokens(text)

    exp = case["expected"]
    forb = case["forbidden"]

    rank = None
    if exp:
        for i, c in enumerate(chunks, start=1):
            if exp in c.get("text", ""):
                rank = i
                break

    stale = bool(forb and forb in text)
    # an irrelevant case passes when nothing at all was injected
    empty_ok = (not exp) and (not text.strip())

    return {
        "id": case["id"],
        "category": case["category"],
        "split": case["split"],
        "query": case["query"],
        "expected": exp,
        "rank": rank,
        "hit": (rank is not None) if exp else empty_ok,
        "stale": stale,
        "tokens": tokens,
        "chunks": len(chunks),
        "breakdown": [{"root": c.get("root"), "scope": c.get("scope"),
                       "score": round(c.get("score", 0), 3),
                       "parts": c.get("parts")} for c in chunks],
    }


def summarize(results):
    n = len(results) or 1
    hits = sum(1 for r in results if r["hit"])
    recall = hits / n

    rr = sum(1.0 / r["rank"] for r in results if r["hit"] and r["rank"])
    mrr = rr / n                          # misses count as zero

    ndcgs = [ndcg_at_k(r["rank"], 3) if r["hit"] else 0.0 for r in results]
    ndcg = sum(ndcgs) / n

    precisions = []
    for r in results:
        if r["hit"] and r["chunks"]:
            precisions.append(1.0 / r["chunks"])
        else:
            precisions.append(0.0)
    precision = sum(precisions) / n

    stale = sum(1 for r in results if r["stale"])
    tokens = [r["tokens"] for r in results]

    return {
        "cases": len(results),
        "recall": recall,
        "precision": precision,
        "mrr": mrr,
        "ndcg": ndcg,
        "stale_rate": stale / n,
        "avg_tokens": sum(tokens) / n if tokens else 0,
        "max_tokens": max(tokens) if tokens else 0,
    }


def by_category(results):
    out = {}
    for r in results:
        out.setdefault(r["category"], []).append(r)
    return {k: summarize(v) for k, v in out.items()}


# --------------------------------------------------------------------- main
def main(argv=None):
    argv = argv or sys.argv[1:]
    verbose = "-v" in argv or "--verbose" in argv
    split_filter = None
    for a in argv:
        if a.startswith("--split="):
            split_filter = a.split("=", 1)[1]

    build_world()
    all_cases = cases()
    if split_filter:
        all_cases = [c for c in all_cases if c["split"] == split_filter]

    try:
        results = [run_case(c) for c in all_cases]
    finally:
        m.set_session(None)
        wg.set_session(None)
        shutil.rmtree(SCRATCH, ignore_errors=True)

    dev = [r for r in results if r["split"] == "dev"]
    hold = [r for r in results if r["split"] == "holdout"]

    print("=" * 66)
    print(" 记忆检索 Benchmark")
    print("=" * 66)

    if verbose:
        print()
        for r in results:
            mark = "OK  " if r["hit"] else ("STALE" if r["stale"] else "MISS")
            print("  %-8s %-12s %-6s rank=%-4s %3d tok  %s"
                  % (r["id"], r["category"], mark,
                     r["rank"] if r["rank"] else "-", r["tokens"], r["query"]))
            for b in r["breakdown"]:
                print("       [%s/%s] score=%.3f parts=%s"
                      % (b["scope"], b["root"], b["score"], b["parts"]))

    print()
    print("  分集结果")
    print("  %-10s %4s %7s %9s %7s %7s %9s %8s"
          % ("split", "n", "Recall", "Precision", "MRR", "NDCG@3", "Stale", "Tok"))
    for name, rs in (("dev", dev), ("holdout", hold), ("all", results)):
        if not rs:
            continue
        s = summarize(rs)
        print("  %-10s %4d %7.2f %9.2f %7.3f %7.3f %9.2f %8.0f"
              % (name, s["cases"], s["recall"], s["precision"], s["mrr"],
                 s["ndcg"], s["stale_rate"], s["avg_tokens"]))

    print()
    print("  按类别")
    print("  %-12s %4s %7s %7s %7s %8s"
          % ("category", "n", "Recall", "MRR", "NDCG@3", "Stale"))
    for cat, s in sorted(by_category(results).items()):
        print("  %-12s %4d %7.2f %7.3f %7.3f %8.2f"
              % (cat, s["cases"], s["recall"], s["mrr"], s["ndcg"],
                 s["stale_rate"]))

    # ---- semantic split, reported separately because the dev/holdout gap is
    # the whole finding. Dev hints were written while looking at dev questions;
    # holdout questions were written first and never referenced. A pass on dev
    # proves the mechanism works. Only a holdout pass would prove it generalises.
    sem = [r for r in results if r["category"] == "semantic"]
    if sem:
        sd = [r for r in sem if r["split"] == "dev"]
        sh = [r for r in sem if r["split"] == "holdout"]
        print()
        print("  语义检索（线索层）")
        for name, rs in (("dev", sd), ("holdout", sh)):
            if not rs:
                continue
            hit = sum(1 for r in rs if r["hit"])
            print("  %-8s %d/%d 命中" % (name, hit, len(rs)))
        if sd and sh:
            dh = sum(1 for r in sd if r["hit"]) / max(1, len(sd))
            hh = sum(1 for r in sh if r["hit"]) / max(1, len(sh))
            gap = dh - hh
            verdict = ("线索层覆盖了写作时想到的问法，但没有泛化"
                       if gap >= 0.4 else
                       "dev 与 holdout 接近，可能具备泛化")
            print("  dev %.0f%% vs holdout %.0f%% → %s"
                  % (dh * 100, hh * 100, verdict))

    print()
    print("=" * 66)

    s_all = summarize(results)
    failed = (s_all["stale_rate"] > 0)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
