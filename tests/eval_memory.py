# eval_memory.py - offline evaluation harness for the memory system
#
# Why this exists: every parameter in this codebase -- source weights, the 0.85
# authority threshold, the 14-day half-life, chunk caps, retrieval budgets -- was
# chosen by reasoning, not measurement. Without a fixed test set there is no way
# to tell whether a change improved retrieval or just moved numbers around.
#
# The design avoids needing a loaded model: retrieval, classification and write
# behaviour are all deterministic functions over fixture data, so the whole
# suite runs in seconds on the CPU.
#
# Metrics, and why not recall alone:
#
#   Recall@K      did the right memory come back at all
#   Precision@K   how much of what came back was relevant
#   MRR           was the right memory ranked first
#   Stale rate    how often a superseded value got returned  (must be 0)
#   Token cost    what the answer costs in context budget
#
# Recall alone is a trap: injecting everything raises recall and ruins precision,
# which makes answers worse. The three are reported together.
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))   # .../tests
ROOT = os.path.dirname(HERE)                        # repo root
SRC = ROOT                                          # src lives under root
for sub in ("memory", "core"):
    p = os.path.join(SRC, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_store as m      # noqa: E402
import dream                  # noqa: E402
import write_guard as wg      # noqa: E402


# --------------------------------------------------------------- fixture setup
def _fresh_mem(root):
    """Point the modules at a scratch directory and reset it."""
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    m.set_root(root)
    m.EVENTS_DIR = os.path.join(root, "events")
    wg.MEM = root
    m.set_session("eval")
    wg.set_session("eval")
    return root


# ---------------------------------------------------------------------- cases
def _seed_basic():
    """A small, known world: three projects, one stale value, one conflict."""
    m.write_decision("项目A预算", "60万", topic_key="proja.budget",
                     source_type="explicit_user", event="项目A启动会")
    m.write_decision("项目A交付", "12月15日", topic_key="proja.delivery",
                     source_type="explicit_user", event="项目A启动会")
    m.write_decision("项目B预算", "80万", topic_key="projb.budget",
                     source_type="explicit_user")
    m.write_decision("项目C负责人", "王五", topic_key="projc.owner",
                     source_type="tool_read")
    # supersede: 项目B预算 80万 -> 85万
    m.write_decision("项目B预算", "85万", topic_key="projb.budget",
                     source_type="explicit_user", event="项目B复盘")


CASES = [
    # (id, query, must_contain, must_not_contain, tags)
    ("exact-1", "项目A预算", "60万", "", ["exact"]),
    ("exact-2", "项目A交付", "12月15日", "", ["exact"]),
    ("exact-3", "项目C负责人", "王五", "", ["exact"]),
    ("event-1", "项目A启动会", "60万", "", ["event_anchor"]),
    ("event-2", "项目B复盘", "85万", "80万", ["event_anchor", "version"]),
    ("stale-1", "项目B预算", "85万", "", ["stale_check"]),
    ("multi-1", "项目", "", "", ["multi"]),
    ("neg-1", "量子纠缠", "", "", ["no_match"]),
]


def run_retrieval(cases=None, k=3):
    cases = cases or CASES
    results = []
    for cid, query, must, must_not, tags in cases:
        chunks = m.build_chunks(query, max_roots=k)
        text = "\n".join(ch.get("text", "") for ch in chunks)
        tokens = m.estimate_tokens(text)

        hit = (must in text) if must else None
        stale = (must_not in text) if must_not else False

        # rank of the chunk carrying the expected value (1-based)
        rank = None
        if must:
            for i, ch in enumerate(chunks, start=1):
                if must in ch.get("text", ""):
                    rank = i
                    break

        results.append({
            "id": cid, "query": query, "hit": hit, "rank": rank,
            "stale": stale, "tokens": tokens, "chunks": len(chunks),
            "tags": tags,
        })
    return results


def summarize(results):
    """Metrics, computed the standard way.

    Two corrections over the first version:

    MRR used to average 1/rank only over the cases that were found. A miss
    contributed nothing rather than 0, so 1 hit out of 10 could report MRR 1.0
    instead of 0.1 -- the metric measured "how well ranked, when found" and
    silently ignored "how often found at all". Standard MRR divides by the
    number of queries, misses included.

    Precision@K is now actually computed. The docstring advertised it from the
    start but the code never did, which made the reported numbers look more
    complete than they were.
    """
    scored = [r for r in results if r["hit"] is not None]
    n = len(scored) or 1

    hits = sum(1 for r in scored if r["hit"])
    recall = hits / n

    # standard MRR: misses count as 0 in the denominator
    rr_sum = 0.0
    for r in scored:
        if r["hit"] and r["rank"]:
            rr_sum += 1.0 / r["rank"]
    mrr = rr_sum / n

    # precision over the cases that had an expectation
    precisions = []
    for r in scored:
        if r["hit"] and r.get("chunks"):
            precisions.append(1.0 / r["chunks"])
        elif r["hit"] is not None:
            precisions.append(0.0)
    precision = (sum(precisions) / len(precisions)) if precisions else 0.0

    stale = sum(1 for r in results if r["stale"])
    tokens = [r["tokens"] for r in results if r["tokens"]]

    return {
        "cases": len(results),
        "scored": len(scored),
        "recall": recall,
        "precision": precision,
        "mrr": mrr,
        "stale_rate": stale / (len(results) or 1),
        "avg_tokens": (sum(tokens) / len(tokens)) if tokens else 0,
        "max_tokens": max(tokens) if tokens else 0,
    }


# ---------------------------------------------------- classification accuracy
def run_classification():
    """Verify dream's five-state decision against hand-checked expectations."""
    root = os.path.join(m.MEM, "_cls")
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)

    old_mem = m.MEM
    m.set_root(root)
    m.set_session("cls")
    try:
        # Active value must sit LATE so an earlier extraction is a genuine
        # replay. Getting this backwards makes the ignore case untestable -- the
        # first version of this fixture had 60万 at seq 1 and 50万 at seq 2, so
        # 50万 really was newer and "update" was the correct answer, not a bug.
        m.write_decision("预算", "60万", topic_key="x.budget",
                         source_type="dream")
        # 现值 60万 出现在 seq=8（较晚）；50万 出现在 seq=2（更早）-> 重放
        seqs = {("dec", "60万"): 8, ("dec", "50万"): 2, ("dec", "80万"): 9}

        checks = [
            ("new", dream._classify_change(
                "y.new", "任何值", "新维度", {}, 0, 0, "dream")["action"], "new"),
            ("confirm", dream._classify_change(
                "x.budget", "60万", "预算", seqs, 0, 0, "dream")["action"], "confirm"),
            ("update-later", dream._classify_change(
                "x.budget", "80万", "预算", seqs, 0, 0, "dream")["action"], "update"),
            ("ignore-earlier", dream._classify_change(
                "x.budget", "50万", "预算", seqs, 0, 0, "dream")["action"], "ignore"),
            ("conflict-unknown", dream._classify_change(
                "x.budget", "99万", "预算", seqs, 0, 0, "dream")["action"], "conflict"),
        ]

        # authority check: dream cannot overwrite explicit_user even when later
        m.write_decision("预算", "100万", topic_key="x.budget",
                         source_type="explicit_user")
        seqs2 = {("dec", "100万"): 1, ("dec", "120万"): 9}
        checks.append(("authority-block", dream._classify_change(
            "x.budget", "120万", "预算", seqs2, 0, 0, "dream")["action"], "conflict"))

        out = []
        for name, got, want in checks:
            out.append({"name": name, "got": got, "want": want,
                        "ok": got == want})
        return out
    finally:
        m.MEM = old_mem
        m.set_session("eval")


# ---------------------------------------------------------------------- report
def main():
    base = os.path.join(SRC, "data", "_eval")
    root = _fresh_mem(base)
    try:
        _seed_basic()
        results = run_retrieval()
        s = summarize(results)
        cls = run_classification()
    finally:
        m.set_session(None)
        wg.set_session(None)
        shutil.rmtree(base, ignore_errors=True)

    print("=" * 62)
    print(" 记忆系统基线评测")
    print("=" * 62)
    print()
    print("检索")
    for r in results:
        mark = "-" if r["hit"] is None else ("OK" if r["hit"] else "MISS")
        extra = []
        if r["rank"]:
            extra.append("rank=%d" % r["rank"])
        if r["stale"]:
            extra.append("STALE!")
        print("  %-10s %-9s %-12s %s"
              % (r["id"], mark, ",".join(extra) or "-", "%d tok" % r["tokens"]))
    print()
    print("  召回率 Recall@K   %.2f  (%d/%d)"
          % (s["recall"], round(s["recall"] * s["scored"]), s["scored"]))
    print("  精确率 Precision@K %.2f" % s["precision"])
    print("  MRR              %.3f  (miss 计 0)" % s["mrr"])
    print("  过时值召回率      %.2f  %s"
          % (s["stale_rate"], "OK" if s["stale_rate"] == 0 else "FAIL"))
    print("  平均 token       %.0f" % s["avg_tokens"])
    print("  最大 token       %d" % s["max_tokens"])
    print()
    print("变更分类")
    ok = 0
    for c in cls:
        mark = "OK  " if c["ok"] else "FAIL"
        if c["ok"]:
            ok += 1
        print("  %-16s %s  got=%s want=%s"
              % (c["name"], mark, c["got"], c["want"]))
    print()
    print("  正确率 %d/%d" % (ok, len(cls)))
    print()
    print("=" * 62)

    failed = (s["recall"] < 1.0) or (s["stale_rate"] > 0) or (ok < len(cls))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
