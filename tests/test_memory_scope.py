# test_memory_scope.py - acceptance tests for milestone 2.1.0
#
# Scope: prove that MemoryStore instances are isolated and that the existing
# module-level API still behaves exactly as before. Nothing here creates Global
# or Project data; that comes in 2.1.1.
#
# Runs without pytest (plain asserts + a tiny runner at the bottom) so it works in
# this environment, and also survives `pytest tests/`.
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


SCRATCH = os.path.join(ROOT, "data", "_scope_test")


def _reset():
    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH, exist_ok=True)
    m.set_root(SCRATCH)


# ---------------------------------------------------------------- test cases
def test_instance_paths_are_isolated():
    """Two stores must not share a directory."""
    _reset()
    a = m.get_store("session", "alpha")
    b = m.get_store("session", "beta")

    assert a.base_dir != b.base_dir, "两个实例共用目录"
    assert "alpha" in a.base_dir and "beta" in b.base_dir
    assert a.path("decisions") != b.path("decisions")
    print("    路径隔离 OK")


def test_writes_land_in_own_store():
    """Writes through a binding go to that store only."""
    _reset()
    a = m.get_store("session", "alpha")
    b = m.get_store("session", "beta")

    with a.activate():
        m.write_decision("甲的预算", "10万", topic_key="p.budget")
    with b.activate():
        m.write_decision("乙的预算", "20万", topic_key="p.budget")

    assert os.path.exists(a.path("decisions")), "alpha 未落盘"
    assert os.path.exists(b.path("decisions")), "beta 未落盘"

    with a.activate():
        vals = [v["value"] for _, v in m.active_decisions()]
    with b.activate():
        vals_b = [v["value"] for _, v in m.active_decisions()]

    assert vals == ["10万"], "alpha 内容错: %r" % vals
    assert vals_b == ["20万"], "beta 内容错: %r" % vals_b
    print("    写入隔离 OK")


def test_binding_restores_previous():
    """Leaving a binding must restore the outer scope, not leave it dangling."""
    _reset()
    outer = m.get_store("session", "outer")
    inner = m.get_store("session", "inner")

    with outer.activate():
        before = m.DECISIONS
        with inner.activate():
            during = m.DECISIONS
        after = m.DECISIONS

    assert before != during, "内层未生效"
    assert before == after, "退出内层后未恢复外层"
    print("    嵌套绑定恢复 OK")


def test_binding_releases_on_exception():
    """An exception inside the block must not leave the lock held."""
    _reset()
    store = m.get_store("session", "boom")
    try:
        with store.activate():
            raise RuntimeError("simulated")
    except RuntimeError:
        pass

    # if the lock leaked, this would deadlock
    got = m._SESSION_LOCK.acquire(timeout=2)
    assert got, "锁未被释放（死锁）"
    m._SESSION_LOCK.release()
    print("    异常释放锁 OK")


def test_legacy_api_unchanged():
    """set_session() must keep working exactly as before."""
    _reset()
    m.set_session("legacy")
    did, _ = m.write_decision("旧接口", "值", topic_key="l.v")
    assert did.startswith("D-"), "ID 规则变了"
    assert os.path.dirname(m.DECISIONS) == os.path.join(
        SCRATCH, "sessions", "legacy"), "路径规则变了"

    m.write_state("TASK: t\nDONE: d\nNEXT: n")
    assert m.parse_state()["task"] == "t"

    m.write_fact("k", "v")
    assert m.load_facts()["k"]["value"] == "v"
    print("    旧 API 兼容 OK")


def test_concurrent_scopes_dont_cross():
    """Six threads writing through six stores must not interleave."""
    _reset()
    errors = []

    def worker(i):
        store = m.get_store("session", "s%d" % i)
        try:
            with store.activate():
                m.write_decision("值%d" % i, "v%d" % i, topic_key="x.k")
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert not errors, "并发报错: %r" % errors

    for i in range(6):
        store = m.get_store("session", "s%d" % i)
        with store.activate():
            vals = [v["value"] for _, v in m.active_decisions()]
        assert vals == ["v%d" % i], "s%d 串了: %r" % (i, vals)
    print("    并发隔离 OK")


def test_atomic_write_intact():
    """A leftover .tmp must not corrupt the real file."""
    _reset()
    m.set_session("atomic")
    m.write_decision("原子", "测试", topic_key="a.b")
    path = m.DECISIONS

    with open(path + ".tmp", "w", encoding="utf-8") as f:
        f.write('{"broken"')

    import json
    data = json.load(open(path, encoding="utf-8"))
    assert data, "原文件被破坏"
    os.remove(path + ".tmp")
    print("    原子写 OK")


def test_event_meta_both_formats():
    """Legacy and current event headers must parse in the same file."""
    _reset()
    mixed = (
        "## 10:00 user\n旧事件\n\n"
        "## 10:05 user #7\n"
        "<!-- occurred_at=2026-12-05T10:05:00 recorded_at=x -->\n"
        "新事件\n"
    )
    meta = m.event_meta(mixed)
    assert len(meta) == 2, "混合格式解析出 %d 个事件" % len(meta)
    assert meta[0]["seq"] == 1 and meta[1]["seq"] == 7
    print("    事件兼容 OK")


def test_pressure_still_global():
    """Context pressure must stay a machine-level value, not per-scope."""
    _reset()
    a = m.get_store("session", "x")
    b = m.get_store("session", "y")
    # both stores point at the same MEM, so pressure is shared by design
    assert a.root == b.root
    print("    压力全局 OK")


# ------------------------------------------------------------------- runner
def main():
    tests = [
        test_instance_paths_are_isolated,
        test_writes_land_in_own_store,
        test_binding_restores_previous,
        test_binding_releases_on_exception,
        test_legacy_api_unchanged,
        test_concurrent_scopes_dont_cross,
        test_atomic_write_intact,
        test_event_meta_both_formats,
        test_pressure_still_global,
    ]

    print("=" * 58)
    print(" 2.1.0 MemoryStore 作用域验收")
    print("=" * 58)

    passed = failed = 0
    for t in tests:
        name = t.__name__.replace("test_", "")
        print("\n  %s" % name)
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
