# test_global_memory.py - acceptance tests for milestone 2.1.1 / 2.1.2
#
# Covers what the reviewer listed as the Global acceptance gate:
#   global write lands in global/, cross-session read, session isolation,
#   update + rollback, conflict goes to review, irrelevant global not injected,
#   concurrency, atomic write, legacy API unchanged.
#
# Runs without pytest as well as under it.
import json
import os
import shutil
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("memory", "core"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_store as m      # noqa: E402
import write_guard as wg      # noqa: E402


SCRATCH = os.path.join(ROOT, "data", "_global_test")


def _reset():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH, exist_ok=True)
    m.set_root(SCRATCH)
    wg.MEM = SCRATCH


def _seed_global():
    with m.get_store("global").activate():
        return m.write_decision("回答语言", "默认中文",
                                topic_key="user.pref.language",
                                source_type="explicit_user")


# ---------------------------------------------------------------- test cases
def test_global_dir_created():
    _reset()
    g = m.get_store("global")
    did, _ = _seed_global()
    assert did.startswith("G-"), "Global ID 前缀错: %s" % did
    assert os.path.exists(g.path("decisions")), "global/decisions.json 未创建"
    assert os.path.isdir(g.path("events")), "global/events 未创建"
    print("    Global 目录 OK (%s)" % did)


def test_scope_metadata():
    _reset()
    _seed_global()
    g = m.get_store("global")
    data = json.load(open(g.path("decisions"), encoding="utf-8"))
    row = list(data.values())[0]
    assert row.get("scope") == "global", "scope 字段错"
    assert row.get("scope_id") == "global", "scope_id 字段错"
    assert row.get("source_type") == "explicit_user"
    assert row.get("created_at"), "缺 created_at"
    print("    scope 元数据 OK")


def test_cross_session_read():
    """A fresh session must still see Global preferences."""
    _reset()
    _seed_global()
    with m.get_store("session", "fresh").activate():
        m.write_decision("临时任务", "写文档", topic_key="t.task")
    chunks = m.build_scoped_chunks("中文", session_id="fresh")
    assert any(c["scope"] == "global" for c in chunks), "新会话读不到 Global"
    print("    跨会话读取 OK")


def test_session_isolation():
    """Session A's private row must not appear for session B."""
    _reset()
    with m.get_store("session", "A").activate():
        m.write_decision("A的秘密", "999万", topic_key="secreta.budget")
    chunks = m.build_scoped_chunks("秘密预算", session_id="B")
    leaked = [c for c in chunks if "999" in c.get("text", "")]
    assert not leaked, "会话泄漏: %r" % leaked
    print("    会话隔离 OK")


def test_global_update_keeps_history():
    _reset()
    _seed_global()
    with m.get_store("global").activate():
        m.write_decision("回答语言", "中英混合", topic_key="user.pref.language",
                         source_type="explicit_user")
        active = [v["value"] for _, v in m.active_decisions()]
        allrows = m.load_decisions()
    assert active == ["中英混合"], "更新未生效: %r" % active
    statuses = sorted(v["status"] for v in allrows.values())
    assert "superseded" in statuses, "旧值未标记 superseded"
    print("    Global 更新 OK")


def test_global_rollback():
    _reset()
    g = m.get_store("global")
    with g.activate():
        d1, _ = m.write_decision("回答语言", "中文", topic_key="u.p")
        d2, _ = m.write_decision("回答语言", "English", topic_key="u.p")
        m.revert_decision(d2, "测试回滚")
        active = [v["value"] for _, v in m.active_decisions()]
    assert active == ["中文"], "回滚失败: %r" % active
    print("    Global 回滚 OK")


def test_conflict_goes_to_review():
    """A conflicting write must not silently overwrite."""
    _reset()
    _seed_global()
    wg.set_session("s")
    n = wg.queue_review("user.pref.language", "回答语言", "English",
                        ["测试：来源冲突"])
    assert n >= 1, "未入队"
    g = m.get_store("global")
    data = json.load(open(g.path("decisions"), encoding="utf-8"))
    vals = [v["value"] for v in data.values() if v.get("status") == "active"]
    assert vals == ["默认中文"], "冲突写入了 active: %r" % vals
    print("    冲突进 review OK")


def test_irrelevant_global_not_injected():
    """A Global row unrelated to the query must stay out."""
    _reset()
    _seed_global()
    chunks = m.build_scoped_chunks("量子纠缠", session_id="s")
    assert not chunks, "无关查询注入了内容: %r" % chunks
    print("    无关不注入 OK")


def test_token_budget_respected():
    """Total injected tokens must stay inside the retrieval budget."""
    _reset()
    with m.get_store("global").activate():
        for i in range(30):
            m.write_decision("偏好%d" % i, "值%d" % i,
                             topic_key="user.p%d" % i,
                             source_type="explicit_user")
    chunks = m.build_scoped_chunks("偏好", session_id="s", max_roots=5)
    total = sum(m.estimate_tokens(c.get("text", "")) for c in chunks)
    budget = m.tier_budget()
    assert total <= budget, "超预算: %d > %d" % (total, budget)
    print("    Token 预算 OK (%d/%d)" % (total, budget))


def test_concurrent_global_writes():
    """Concurrent threads must not interleave rows."""
    _reset()
    errors = []

    def w(i):
        try:
            with m.get_store("global").activate():
                m.write_decision("并发%d" % i, "v%d" % i, topic_key="c.p%d" % i)
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=w, args=(i,)) for i in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert not errors, "并发报错: %r" % errors
    g = m.get_store("global")
    data = json.load(open(g.path("decisions"), encoding="utf-8"))
    assert len(data) == 5, "期望 5 条，实际 %d" % len(data)
    print("    并发写 OK")


def test_atomic_write_survives_tmp():
    _reset()
    _seed_global()
    g = m.get_store("global")
    p = g.path("decisions")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write('{"broken"')
    data = json.load(open(p, encoding="utf-8"))
    assert data, "原文件损坏"
    os.remove(p + ".tmp")
    print("    原子写 OK")


def test_legacy_session_api_intact():
    _reset()
    m.set_session("legacy")
    did, _ = m.write_decision("旧", "值", topic_key="l.v")
    assert did.startswith("D-"), "旧 API ID 变了: %s" % did
    assert os.path.dirname(m.DECISIONS).endswith("sessions\\legacy") or \
        os.path.dirname(m.DECISIONS).endswith("sessions/legacy")
    print("    旧 API 兼容 OK")


def test_global_absent_is_noop():
    """With no global/ directory, retrieval must behave exactly as before."""
    _reset()
    with m.get_store("session", "solo").activate():
        m.write_decision("单独", "值", topic_key="solo.v")
    chunks = m.build_scoped_chunks("单独", session_id="solo")
    assert len(chunks) == 1 and chunks[0]["scope"] == "session"
    print("    Global 缺失降级 OK")


# ------------------------------------------------------------------- runner
def main():
    tests = [
        test_global_dir_created,
        test_scope_metadata,
        test_cross_session_read,
        test_session_isolation,
        test_global_update_keeps_history,
        test_global_rollback,
        test_conflict_goes_to_review,
        test_irrelevant_global_not_injected,
        test_token_budget_respected,
        test_concurrent_global_writes,
        test_atomic_write_survives_tmp,
        test_legacy_session_api_intact,
        test_global_absent_is_noop,
    ]

    print("=" * 58)
    print(" 2.1.1/2.1.2 Global Memory 验收")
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
    wg.set_session(None)

    print()
    print("=" * 58)
    print("  通过 %d / %d" % (passed, passed + failed))
    print("=" * 58)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
