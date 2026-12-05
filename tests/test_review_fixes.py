# test_review_fixes.py - regression tests for the code-review findings
#
# Each test corresponds to one numbered problem in the review. They exist so the
# specific defect cannot come back silently: the fixation on "preserve history"
# and "never lose events" is easy to undo by a later refactor that looks
# harmless.
#
#   1  dream cursor advanced past blocks that were truncated away
#   2  unanchored active value bypassed the authority check
#   3  dream cursor shared one file across scopes
#   4  same-root chunks from different scopes overwrote each other
#   5  event ordering used write order instead of occurred_at
#   6  a corrupt JSON file was read as {} and then overwritten
#   7  MRR ignored misses; Precision@K advertised but not computed
import json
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
import dream                  # noqa: E402


SCRATCH = os.path.join(ROOT, "data", "_fix_test")


def _reset():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH, exist_ok=True)
    m.set_root(SCRATCH)
    dream.MEM = SCRATCH


# ---------------------------------------------------------------- 1 cursor
def test_cursor_never_skips_blocks():
    """A batch bigger than max_chars must not advance the cursor past what fit."""
    _reset()
    m.set_session("c")
    for i in range(10):
        m.append_event(("E%02d " % i) + "x" * 1200, role="turn")

    text, n = dream.read_events_since(0, max_chars=6000)
    assert n < 10, "本应只容纳部分块，实际返回 %d" % n
    assert len(text) <= 6200, "返回文本超预算: %d" % len(text)

    pos, read = 0, 0
    for _ in range(20):
        t, k = dream.read_events_since(pos, max_chars=6000)
        if k == 0:
            break
        read += k
        pos += k
    assert read == 10, "分批读只覆盖 %d/10 块 -- 有事件会被永久跳过" % read
    print("    10 块分 %d 轮全覆盖" % ((read + 3) // 4))


def test_oversized_single_block_still_processed():
    """One block larger than the budget must be handed over whole, not stuck."""
    _reset()
    m.set_session("big")
    m.append_event("超大块 " + "y" * 8000, role="turn")

    text, n = dream.read_events_since(0, max_chars=6000)
    assert n == 1, "超大块未返回: n=%d" % n
    assert len(text) > 6000, "超大块被截断了（尾部内容会永远丢失）"
    print("    超大块整块返回")


# ------------------------------------------------------------- 2 authority
def test_unanchored_value_still_checks_authority():
    """No event anchor for the current value must not grant a free update."""
    _reset()
    m.set_session("a")
    m.write_decision("预算", "100万", topic_key="x.budget",
                     source_type="explicit_user")

    # new value locatable, current value not -> was an unconditional UPDATE
    seqs = {("x.budget", "120万"): "2026-12-05T10:00:00"}
    r = dream._classify_change("x.budget", "120万", "预算", seqs, 0, 10, "dream")
    assert r["action"] == "conflict", \
        "dream 覆盖了用户明确值: %s" % r["action"]

    # same source strength should be allowed
    r2 = dream._classify_change("x.budget", "120万", "预算", seqs, 0, 10,
                                "explicit_user")
    assert r2["action"] == "update", "同强度来源被误拒: %s" % r2["action"]
    print("    dream 被拦，同强度放行")


# ---------------------------------------------------------------- 3 per-scope
def test_dream_state_is_per_scope():
    """Each scope needs its own cursor file."""
    _reset()
    with m.get_store("session", "A").activate():
        pa = str(dream.DREAM_STATE)
    with m.get_store("global").activate():
        pg = str(dream.DREAM_STATE)
    assert pa != pg, "两个作用域共用游标文件: %s" % pa
    assert "sessions" in pa and "global" in pg
    print("    A 与 Global 游标分离")


# ------------------------------------------------------------- 4 merge keys
def test_same_root_chunks_from_both_scopes_survive():
    """A Session chunk must not evict the Global chunk with the same root."""
    _reset()
    with m.get_store("global").activate():
        m.write_decision("回答语言", "默认中文", topic_key="user.language",
                         source_type="explicit_user")
        m.write_decision("时区", "UTC+8", topic_key="user.timezone",
                         source_type="explicit_user")
    with m.get_store("session", "S").activate():
        m.write_decision("当前任务", "写文档", topic_key="user.task",
                         source_type="explicit_user")

    chunks = m.build_scoped_chunks("user", session_id="S", max_roots=5)
    scopes = {c["scope"] for c in chunks}
    assert "global" in scopes and "session" in scopes, \
        "同 root 的组块互相覆盖了: %r" % scopes

    gl = [c for c in chunks if c["scope"] == "global"][0]
    assert "默认中文" in gl["text"] and "UTC+8" in gl["text"], \
        "Global 维度丢失: %s" % gl["text"]
    print("    两作用域同 root 共存")


def test_chunks_carry_relevance_score():
    """Ranking needs a score; without it the sort key was a constant."""
    _reset()
    m.set_session("s")
    m.write_decision("预算", "60万", topic_key="p.budget")
    chunks = m.build_chunks("预算")
    assert chunks and "score" in chunks[0], "组块未携带分数"
    assert chunks[0]["score"] > 0, "分数为 0"
    print("    组块带分数 %.1f" % chunks[0]["score"])


# ----------------------------------------------------------------- 5 ordering
def test_late_import_does_not_look_newer():
    """A back-dated event recorded later must sort by when it happened."""
    _reset()
    m.set_session("L")
    m.append_event("预算80万", role="user", occurred_at="2026-12-05T10:00:00")
    m.append_event("旧记录预算60万", role="import",
                   occurred_at="2026-12-03T09:00:00")

    import glob
    txt = "".join(open(f, encoding="utf-8").read()
                  for f in sorted(glob.glob(
                      os.path.join(m.EVENTS_DIR, "*.md"))))
    decs = [{"value": "80万", "topic_key": "p.budget"},
            {"value": "60万", "topic_key": "p.budget"}]
    seqs = dream._build_event_seqs(txt, decs)

    a = seqs.get(("p.budget", "80万"))
    b = seqs.get(("p.budget", "60万"))
    assert a and b, "定位失败: %r" % seqs
    assert a > b, "迟到补录的旧事件被判成更新: %s vs %s" % (b, a)
    print("    按 occurred_at 排序正确")


def test_event_key_includes_topic_key():
    """Same value in two dimensions must not share one position."""
    _reset()
    m.set_session("k")
    m.append_event("预算100万", role="user", occurred_at="2026-12-01T10:00:00")
    m.append_event("估值100万", role="user", occurred_at="2026-12-05T10:00:00")

    import glob
    txt = "".join(open(f, encoding="utf-8").read()
                  for f in sorted(glob.glob(
                      os.path.join(m.EVENTS_DIR, "*.md"))))
    decs = [{"value": "100万", "topic_key": "p.budget"},
            {"value": "100万", "topic_key": "p.value"}]
    seqs = dream._build_event_seqs(txt, decs)

    kb = seqs.get(("p.budget", "100万"))
    kv = seqs.get(("p.value", "100万"))

    # Both dimensions resolve to the same ambiguous marker. Borrowing one
    # dimension's timestamp for the other would be worse than admitting the
    # ambiguity: classification turns this into a conflict instead of guessing.
    assert kb == dream.AMBIGUOUS_POS and kv == dream.AMBIGUOUS_POS, \
        "同值未标歧义: %s / %s" % (kb, kv)
    print("    同值标为歧义，不互相借用位置")


# -------------------------------------------------------------- 6 corruption
def test_corrupt_json_raises_instead_of_returning_empty():
    """A broken file must not be silently read as {} and then overwritten."""
    _reset()
    m.set_session("corrupt")
    m.write_decision("原值", "重要", topic_key="keep.me")
    path = m.DECISIONS

    with open(path, "w", encoding="utf-8") as f:
        f.write('{"broken": ')

    raised = False
    try:
        m.load_decisions()
    except m.MemoryCorruptError:
        raised = True
    assert raised, "损坏文件被当成空字典返回了"

    # the original bytes must still be there, untouched
    raw = open(path, encoding="utf-8").read()
    assert raw == '{"broken": ', "损坏文件被改写了"
    assert os.path.exists(path + ".corrupt"), "未留副本"
    print("    报错并保留原文件")


# ------------------------------------------------------------------ 7 metrics
def test_mrr_counts_misses():
    """MRR must divide by all queries, not just the hits."""
    sys.path.insert(0, HERE)
    import eval_memory as ev

    results = [
        {"hit": True, "rank": 1, "stale": False, "tokens": 10, "chunks": 1,
         "id": "a", "query": "q", "tags": []},
        {"hit": False, "rank": None, "stale": False, "tokens": 10, "chunks": 1,
         "id": "b", "query": "q", "tags": []},
    ]
    s = ev.summarize(results)
    # 1 hit at rank 1 out of 2 queries -> 0.5, not 1.0
    assert abs(s["mrr"] - 0.5) < 1e-9, "MRR 未计 miss: %.3f" % s["mrr"]
    assert "precision" in s, "未计算 Precision"
    print("    MRR=%.2f（miss 计 0）" % s["mrr"])


# ------------------------------------------------------------------- runner
def main():
    tests = [
        test_cursor_never_skips_blocks,
        test_oversized_single_block_still_processed,
        test_unanchored_value_still_checks_authority,
        test_dream_state_is_per_scope,
        test_same_root_chunks_from_both_scopes_survive,
        test_chunks_carry_relevance_score,
        test_late_import_does_not_look_newer,
        test_event_key_includes_topic_key,
        test_corrupt_json_raises_instead_of_returning_empty,
        test_mrr_counts_misses,
    ]

    print("=" * 58)
    print(" 代码评审 7 项修复的回归测试")
    print("=" * 58)

    passed = failed = 0
    for t in tests:
        print("\n  %s" % t.__name__.replace("test_", ""))
        try:
            t()
            passed += 1
        except AssertionError as e:
            print("    FAIL: %s" % e)
            failed += 1
        except Exception as e:
            print("    ERROR: %r" % e)
            failed += 1

    shutil.rmtree(SCRATCH, ignore_errors=True)
    m.set_session(None)

    print()
    print("=" * 58)
    print("  通过 %d / %d" % (passed, passed + failed))
    print("=" * 58)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
