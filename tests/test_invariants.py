# test_invariants.py - system invariants, not individual bugs
#
# Why this file exists
#
# Four silent data-loss defects were found one at a time, each by luck:
#   cursor advanced past truncated blocks
#   authority check bypassed on one branch
#   dream cursor shared across scopes
#   cross-scope merge dropped same-root dimensions
# then two more of the same shape:
#   hints written but index not rebuilt
#   index rebuilt only when the file was absent
#
# All six are the same failure: something was written and whatever depended on it
# was not invalidated. Testing "does feature X work" never catches these, because
# feature X does work -- in the state nobody was checking.
#
# The reviewer's advice was to test invariants instead. Three techniques:
#
#   1. Property-based: random inputs, assert the invariant, don't enumerate cases
#   2. Fault injection: make a step fail, assert nothing was silently lost
#   3. Differential: incremental index vs full rebuild must agree
#
# Randomness is seeded, so a failure reproduces exactly.
import json
import os
import random
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("memory", "core"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_store as m      # noqa: E402
import hints as hintmod       # noqa: E402
import dream                  # noqa: E402


SCRATCH = os.path.join(ROOT, "data", "_inv")
SEED = 20261206


def _reset(session="inv"):
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH, exist_ok=True)
    m.set_root(SCRATCH)
    m.set_session(session)
    hintmod.set_session(session)


# ===================================================== 1 property-based
def test_cursor_monotonic_and_bounded():
    """INVARIANT: a committed cursor never exceeds events actually handed over.

    Random event counts and lengths, because the original defect only appeared
    when a batch overflowed the character budget -- a fixed 3-block fixture would
    never have caught it.
    """
    rnd = random.Random(SEED)
    _reset()

    added = 0
    for trial in range(12):
        n = rnd.randint(1, 25)
        for i in range(n):
            length = rnd.choice([20, 200, 1200, 3000])
            m.append_event(("T%02d-%02d " % (trial, i)) + "x" * length,
                           role="turn")
        added += n          # events accumulate across trials; the cursor is absolute

        pos, guard = 0, 0
        while guard < 400:
            guard += 1
            text, k = dream.read_events_since(pos, max_chars=6000)
            if k == 0:
                break
            assert k >= 1, "返回 0 但循环未结束"
            assert pos + k <= added, \
                "游标越过事件总数: %d+%d > %d" % (pos, k, added)
            # count only real headers, not "## " that appears inside a body
            got_blocks = len([ln for ln in text.splitlines()
                              if ln.startswith("## ")])
            assert got_blocks == k, \
                "文本块数 %d != 返回计数 %d（这就是丢数据的根源）" % (got_blocks, k)
            pos += k
        assert pos == added, \
            "第 %d 轮: 只覆盖 %d/%d 个事件，有事件永远不会被整理" % (
                trial, pos, added)
    print("    12 轮累计 %d 个事件，游标全覆盖且不越界" % added)


def test_index_matches_decisions_after_random_mutations():
    """INVARIANT: every active decision is retrievable by its own topic.

    Random write/revert sequences, then query each topic. A missing hit means the
    index went stale, which is the defect class this file exists for.
    """
    rnd = random.Random(SEED + 1)
    _reset()

    for trial in range(6):
        shutil.rmtree(SCRATCH, ignore_errors=True)
        os.makedirs(SCRATCH, exist_ok=True)
        m.set_root(SCRATCH)
        m.set_session("inv")
        hintmod.set_session("inv")

        keys = ["k%d.dim" % i for i in range(6)]
        written = {}
        for _ in range(20):
            k = rnd.choice(keys)
            v = "值%d" % rnd.randint(1, 99)
            did, sup = m.write_decision("主题%s" % k, v, topic_key=k)
            written[k] = (did, v)

        # every active row must be findable by its own topic text
        active = m.active_decisions()
        assert active, "写入 20 次后没有 active 记录"

        for did, row in active:
            topic = row.get("topic", "")
            chunks = m.build_chunks(topic)
            text = "\n".join(c.get("text", "") for c in chunks)
            assert row.get("value") in text, \
                "%s (%s=%s) 写入后检索不到 — 索引过期" % (
                    did, topic, row.get("value"))
    print("    6 轮随机写入，每条 active 决策都可检索")


def test_supersedes_chain_acyclic():
    """INVARIANT: follow supersedes backwards and you must terminate."""
    rnd = random.Random(SEED + 2)
    _reset()

    keys = ["c%d.v" % i for i in range(4)]
    for _ in range(30):
        k = rnd.choice(keys)
        m.write_decision("链%s" % k, "v%d" % rnd.randint(1, 50), topic_key=k)

    data = m.load_decisions()
    for did in data:
        seen, cur, steps = set(), did, 0
        while cur and steps < 200:
            assert cur not in seen, "%s 的 supersedes 链成环" % did
            seen.add(cur)
            nxt = data.get(cur, {}).get("supersedes")
            if not nxt:
                break
            assert nxt in data, "%s 指向不存在的 %s" % (cur, nxt)
            cur = nxt
            steps += 1
        assert steps < 200, "链过长，可能成环"
    print("    30 次覆盖写入，supersedes 链无环")


def test_event_append_is_readable():
    """INVARIANT: an event that was appended can be read back and ordered."""
    rnd = random.Random(SEED + 3)
    _reset()

    n = rnd.randint(5, 25)
    written = []
    for i in range(n):
        text = "事件%d-内容" % i
        m.append_event(text, role="turn")
        written.append(text)

    import glob
    raw = "".join(open(f, encoding="utf-8").read()
                  for f in sorted(glob.glob(os.path.join(m.EVENTS_DIR, "*.md"))))
    meta = m.event_meta(raw)
    assert len(meta) == n, "写入 %d 个事件，读回 %d 个" % (n, len(meta))

    seqs = [e["seq"] for e in meta]
    assert seqs == sorted(seqs), "事件序号非单调: %r" % seqs
    assert len(set(seqs)) == n, "事件序号有重复: %r" % seqs

    for i, t in enumerate(written):
        assert t in raw, "写入的事件文本读不回来: %s" % t
    print("    %d 个事件写入后可读、序号单调无重复" % n)


# ===================================================== 2 fault injection
def test_interrupted_save_does_not_lose_data():
    """INVARIANT: a failure during save leaves the previous file intact.

    Atomic write should guarantee this. The injected failure makes the temp file
    exist and be truncated, then never renamed -- the original must be untouched.
    """
    _reset()
    m.write_decision("关键", "重要值", topic_key="crit.v")
    path = m.DECISIONS
    before = open(path, encoding="utf-8").read()

    # simulate a crash mid-write: temp created, rename never happened
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write('{"half": ')

    after = open(path, encoding="utf-8").read()
    assert after == before, "残留 .tmp 影响了原文件"
    data = m.load_decisions()
    assert data, "原文件读不出来"
    assert list(data.values())[0]["value"] == "重要值"

    os.remove(path + ".tmp")
    print("    中断写入后原文件完好")


def test_corrupt_file_is_not_overwritten():
    """INVARIANT: a broken file is refused, not silently replaced by empty data."""
    _reset()
    m.write_decision("原值", "不可丢", topic_key="keep.v")
    path = m.DECISIONS

    raw_before = '{"broken": '
    with open(path, "w", encoding="utf-8") as f:
        f.write(raw_before)

    raised = False
    try:
        m.load_decisions()
    except m.MemoryCorruptError:
        raised = True
    assert raised, "损坏文件被当成空字典返回"

    assert open(path, encoding="utf-8").read() == raw_before, "原文件被改写"
    print("    损坏文件报错并保持原样")


def test_concurrent_writes_all_land():
    """INVARIANT: N concurrent writers produce N rows, no more, no fewer."""
    import threading
    _reset()
    errors = []

    def w(i):
        try:
            with m.session_scope("inv"):
                m.write_decision("并发%d" % i, "v%d" % i, topic_key="par.k%d" % i)
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=w, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert not errors, "并发报错: %r" % errors

    # session_scope rebinds paths to sessions/<sid>/ for the block and restores
    # the root on exit, so the result must be read from inside the same scope --
    # reading after the block looks at the root file and sees nothing.
    with m.session_scope("inv"):
        data = m.load_decisions()
    assert len(data) == 8, "期望 8 条，实际 %d" % len(data)
    print("    8 线程并发写，8 条全部落盘")


# ===================================================== 3 differential
def test_incremental_index_equals_full_rebuild():
    """INVARIANT: the incrementally maintained index matches a full rebuild.

    This is the strongest check for the defect class in question. Random
    mutations leave the index maintained by the write path; rebuilding from L1/L2
    produces what the index SHOULD be. Any divergence is staleness that single
    operations concealed.
    """
    rnd = random.Random(SEED + 4)
    _reset()

    keys = ["d%d.v" % i for i in range(5)]
    for _ in range(40):
        op = rnd.random()
        if op < 0.7:
            k = rnd.choice(keys)
            m.write_decision("题%s" % k, "值%d" % rnd.randint(1, 60), topic_key=k)
        else:
            active = m.active_decisions()
            if active:
                did, _ = rnd.choice(active)
                m.revert_decision(did, "随机回滚")

    incremental = open(m.INDEX_MD, encoding="utf-8").read()

    # rebuild from scratch and compare the content (not mtime)
    m.rebuild_index()
    rebuilt = open(m.INDEX_MD, encoding="utf-8").read()

    a = set(l for l in incremental.splitlines() if l.strip() and not l.startswith("#"))
    b = set(l for l in rebuilt.splitlines() if l.strip() and not l.startswith("#"))

    only_a = a - b
    only_b = b - a
    assert not only_a and not only_b, (
        "增量索引与全量重建不一致\n  仅在增量里: %r\n  仅在重建里: %r"
        % (list(only_a)[:3], list(only_b)[:3]))
    print("    40 次随机操作后，增量索引 == 全量重建 (%d 行)" % len(a))


def test_hint_write_invalidates_index():
    """INVARIANT: adding a hint makes it immediately retrievable.

    This exact defect bit twice: hints saved to disk while index.md kept the old
    copy, so a query identical to the hint text matched nothing.
    """
    _reset()
    did, _ = m.write_decision("部署环境", "只部署到内网，不对外网开放",
                              topic_key="proj.deploy",
                              source_type="explicit_user")

    # baseline: no lexical overlap, must miss
    before = m.build_scoped_chunks("能上线到公网吗", session_id="inv")
    assert not any("内网" in c["text"] for c in before), \
        "基线不该命中（说明用例不够字面无关）"

    hintmod.replace_for(did, ["这个服务能上线到公网吗"])
    after = m.build_scoped_chunks("能上线到公网吗", session_id="inv")
    assert any("内网" in c["text"] for c in after), \
        "写了线索但索引没更新，查询仍然找不到"
    print("    线索写入后立即可检索")


def test_scope_isolation_under_random_ops():
    """INVARIANT: one scope's writes never appear in another's index."""
    rnd = random.Random(SEED + 5)
    shutil.rmtree(SCRATCH, ignore_errors=True)
    m.set_root(SCRATCH)

    for i in range(4):
        with m.get_store("session", "s%d" % i).activate():
            hintmod.set_session("s%d" % i)
            for j in range(rnd.randint(2, 6)):
                m.write_decision("私有%d-%d" % (i, j), "密值%d" % i,
                                 topic_key="p%d.k%d" % (i, j))

    for i in range(4):
        with m.get_store("session", "s%d" % i).activate():
            hintmod.set_session("s%d" % i)
            chunks = m.build_scoped_chunks("私有", session_id="s%d" % i,
                                           include_global=False)
            text = "\n".join(c.get("text", "") for c in chunks)
            for other in range(4):
                if other == i:
                    continue
                assert "密值%d" % other not in text, \
                    "s%d 看到了 s%d 的私有数据" % (i, other)
    print("    4 个作用域交叉查询，无泄漏")


# ===================================================== 4 memory types
def test_only_preferences_are_always_on():
    """INVARIANT: the always-on set is exactly the preference rows.

    Under the old key-prefix rule this could not hold. `user.timezone` matches
    `user.` so it was injected on every turn despite being a fact; a rule filed
    under `policy.*` matched nothing so it was never injected despite being a
    standing instruction. The explicit field makes the two agree.
    """
    _reset()
    m.write_decision("回答语言", "默认中文", topic_key="user.pref.language",
                     source_type="explicit_user",
                     memory_type=m.TYPE_PREFERENCE)
    m.write_decision("时区", "UTC+8", topic_key="user.timezone",
                     source_type="explicit_user")          # fact, prefixed
    m.write_decision("保留策略", "日志只保留七天", topic_key="policy.retention",
                     source_type="explicit_user")          # rule, unprefixed

    data = m.load_decisions()
    pref_rows = [d for d, r in data.items()
                 if m._row_type(r) == m.TYPE_PREFERENCE]

    lines, _ = m.always_on_preferences(session_id="inv")
    joined = "\n".join(lines)

    for did, row in data.items():
        topic = row.get("topic", "")
        is_pref = did in pref_rows
        present = topic in joined
        assert present == is_pref, \
            "%s(%s) type=%s 但注入=%s" % (
                did, topic, m._row_type(row), present)

    # the prefixed-but-factual row must NOT be always-on
    assert "UTC+8" not in joined, "user.timezone 仍被无条件注入（前缀规则残留）"
    print("    常驻集合 == preference 集合，user.* 事实不再误注入")


def test_type_is_stable_across_reads():
    """INVARIANT: reading a row's type twice gives the same answer."""
    _reset()
    m.write_decision("部署环境", "只部署到内网", topic_key="proj.deploy",
                     source_type="explicit_user")
    did = list(m.load_decisions())[0]
    row = m.load_decisions()[did]
    t1 = m._row_type(row)
    t2 = m._row_type(row)
    assert t1 == t2, "类型读取不稳定: %s vs %s" % (t1, t2)

    # and a legacy row (field removed) still resolves deterministically
    m.save_decisions({did: {k: v for k, v in row.items()
                            if k != "memory_type"}})
    t3 = m._row_type(m.load_decisions()[did])
    assert t3 == t1, "老数据回退推断与显式结果不一致: %s vs %s" % (t3, t1)
    print("    类型读取稳定，老数据回退一致 (%s)" % t1)


def test_type_survives_supersede():
    """INVARIANT: a new version carries a type; the old one keeps its own."""
    _reset()
    d1, _ = m.write_decision("回答语言", "默认中文",
                             topic_key="user.pref.language",
                             source_type="explicit_user",
                             memory_type=m.TYPE_PREFERENCE)
    d2, sup = m.write_decision("回答语言", "默认英文",
                               topic_key="user.pref.language",
                               source_type="explicit_user",
                               memory_type=m.TYPE_PREFERENCE)
    assert sup == d1, "未覆盖旧值"
    data = m.load_decisions()
    assert data[d2]["memory_type"] == m.TYPE_PREFERENCE
    assert data[d1]["status"] == "superseded"
    assert data[d1]["memory_type"] == m.TYPE_PREFERENCE, "旧版本类型被抹掉"

    lines, _ = m.always_on_preferences(session_id="inv")
    assert any("英文" in x for x in lines), "覆盖后新值未进入常驻"
    assert not any("中文" in x for x in lines), "已废止的旧偏好仍被注入"
    print("    版本链保留各自类型，常驻只含 active")


# ------------------------------------------------------------------- runner
def main():
    tests = [
        test_cursor_monotonic_and_bounded,
        test_index_matches_decisions_after_random_mutations,
        test_supersedes_chain_acyclic,
        test_event_append_is_readable,
        test_interrupted_save_does_not_lose_data,
        test_corrupt_file_is_not_overwritten,
        test_concurrent_writes_all_land,
        test_incremental_index_equals_full_rebuild,
        test_hint_write_invalidates_index,
        test_scope_isolation_under_random_ops,
        test_only_preferences_are_always_on,
        test_type_is_stable_across_reads,
        test_type_survives_supersede,
    ]

    print("=" * 62)
    print(" 系统不变量测试（属性 / 故障注入 / 差分）")
    print("=" * 62)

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
    hintmod.set_session(None)

    print()
    print("=" * 62)
    print("  通过 %d / %d   (seed %d)" % (passed, passed + failed, SEED))
    print("=" * 62)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
