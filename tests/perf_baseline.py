# perf_baseline.py - measure before optimizing, and after
#
# The reviewer's argument for measuring first: "if the real bottleneck is the
# global lock, do not optimize the index; if it is repeated rebuilds, do not reach
# for BM25." Reading the code suggested the index rebuild. Measurement said
# something else entirely.
#
# What the first run found (2026-12-06):
#
#   The suspected cost, full index rebuild, was 1.4 ms at 200 rows -- not a
#   bottleneck. The real cost was in the retrieval path: search() over 201 index
#   rows called strength.score() 4000 times, and every call ran ensure() (two
#   os.makedirs) then opened and parsed the strength file. Profiled: 8060
#   path_exists and 4040 mkdir calls for ONE query.
#
#   Second finding: write_decision rebuilt the index twice, because
#   save_decisions already did it and write_decision did it again.
#
# Both are fixed. The numbers below let any later change be compared against
# this point.
#
# Methodology note, because getting it wrong produced three false conclusions
# before the numbers settled:
#
#   warm up before timing        first-touch costs are not steady state
#   fresh directory per trial    otherwise the OS caches identical writes and the
#                                same 67 KB write measures 2 ms instead of 20
#   median, not mean             one GC pause skews a mean badly
#   time the whole operation     summing individually-timed parts double-counts
#                                nested calls (rebuild calls load, which counts
#                                twice)
import json
import os
import shutil
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("memory", "core"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import memory_store as m      # noqa: E402
import strength as strength   # noqa: E402
import hints as hintmod       # noqa: E402


SCRATCH = os.path.join(ROOT, "data", "_perf")
SIZES = (50, 200, 500)


def _fresh(tag="perf"):
    d = os.path.join(SCRATCH, tag)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    m.set_root(d)
    m.set_session(tag)
    hintmod.set_session(tag)
    return d


def _seed(n):
    for i in range(n):
        m.write_decision("主题%d" % i, "值%d" % i,
                         topic_key="ent%d.dim%d" % (i % 20, i),
                         source_type="explicit_user")


def _bench(label, fn, warm=5, n=30):
    for _ in range(warm):
        fn()
    samples = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    med = samples[len(samples) // 2]
    if label:
        print("  %-38s %9.3f ms" % (label, med))
    return med


def bench_operations():
    """Per-operation cost at a fixed size. These are the numbers that matter."""
    print("\n  单项操作（200 条数据）")
    print("  " + "-" * 50)
    d = _fresh("ops")
    _seed(200)
    data = m.load_decisions()

    out = {}
    out["load"] = _bench("load_decisions", m.load_decisions)
    out["write"] = _bench("_atomic_write_json (67 KB)",
                          lambda: m._atomic_write_json(m.DECISIONS, data))
    out["save"] = _bench("save_decisions (rebuild=False)",
                         lambda: m.save_decisions(data, rebuild=False))
    out["rebuild"] = _bench("rebuild_index", m.rebuild_index)
    out["save_rebuild"] = _bench("save_decisions (rebuild=True)",
                                 lambda: m.save_decisions(data))
    out["append"] = _bench("append_event", lambda: m.append_event("测试"))
    out["search"] = _bench("search", lambda: m.search("题5"))
    out["retrieve"] = _bench("build_scoped_chunks",
                             lambda: m.build_scoped_chunks("题5",
                                                           session_id="ops"))
    out["prefs"] = _bench("always_on_preferences",
                          lambda: m.always_on_preferences(session_id="ops"))
    shutil.rmtree(d, ignore_errors=True)
    return out


def bench_write_cold_vs_warm():
    """Separate first-touch from steady state, and be careful what "steady" means.

    Three measurement mistakes produced wildly different numbers for the same
    operation before this settled:

      1. Timing 50 writes immediately after seeding a fresh directory reported
         16-22 ms each. That is first-touch cost: the OS is still settling the
         file, and page cache is cold.

      2. Timing a loop that also INSERTS rows reports the cost of each write
         against a file that has just grown, so every iteration reads a slightly
         larger file. It read 14-22 ms.

      3. Reading load_decisions once after an unrelated operation reported 44 ms
         -- the first read in a process pays for page cache, later ones are
         memory-speed.

    Measured properly -- one write against a settled file, with the operation
    itself warmed -- a write is about 1 ms. The number reported here is that one,
    plus the cold-start figure for contrast.
    """
    print("\n  写入成本")

    # cold: fresh directory, first writes
    cold = []
    for trial in range(3):
        d = _fresh("c%d" % trial)
        t0 = time.perf_counter()
        for i in range(50):
            m.write_decision("冷%d" % i, "值%d" % i,
                             topic_key="ent%d.dim%d" % (i % 20, i))
        cold.append((time.perf_counter() - t0) * 1000 / 50)
        shutil.rmtree(d, ignore_errors=True)
    cold.sort()
    print("  %-40s %8.3f ms" % ("新目录前 50 条（冷）", cold[len(cold) // 2]))

    # steady: settled file, single writes, warmed
    d = _fresh("w")
    _seed(200)
    for i in range(10):                       # warm the code path itself
        m.write_decision("预热%d" % i, "v", topic_key="warm.k%d" % i)
    _seed(0)

    samples = []
    for i in range(40):
        t0 = time.perf_counter()
        m.write_decision("稳态%d" % i, "v", topic_key="steady.k%d" % i)
        samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    med = samples[len(samples) // 2]
    print("  %-40s %8.3f ms" % ("已稳定文件上的单次写入", med))
    print("  %-40s %8.3f - %.3f ms" % ("范围", samples[0], samples[-1]))
    shutil.rmtree(d, ignore_errors=True)
    return med


def bench_scaling():
    """How operations grow with data size."""
    print("\n  随数据量的伸缩")
    print("  %8s %12s %12s %12s" % ("N", "写入(ms)", "检索(ms)", "重建(ms)"))

    for n in SIZES:
        d = _fresh("s%d" % n)
        _seed(n)

        t0 = time.perf_counter()
        m.write_decision("额外", "v", topic_key="x.y")
        w = (time.perf_counter() - t0) * 1000

        r = _bench("", lambda: m.build_scoped_chunks("主题5", session_id="s%d" % n),
                   warm=3, n=10)
        rb = _bench("", m.rebuild_index, warm=3, n=10)
        print("  %8d %12.2f %12.2f %12.2f" % (n, w, r, rb))
        shutil.rmtree(d, ignore_errors=True)


def bench_rebuild_calls():
    """Count index rebuilds per write. Two was the pre-fix value."""
    print("\n  每次写入触发的索引重建次数")
    d = _fresh("cnt")
    _seed(50)

    calls = {"n": 0}
    real = m.rebuild_index

    def counting(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    m.rebuild_index = counting
    try:
        m.write_decision("计数", "v", topic_key="cnt.k")
    finally:
        m.rebuild_index = real
    shutil.rmtree(d, ignore_errors=True)

    print("  %-38s %9d" % ("rebuild_index 调用次数", calls["n"]))
    print("  (%s)" % ("正常" if calls["n"] <= 1 else "存在重复重建"))
    return calls["n"]


def bench_strength_cost():
    """Is the strength file read per row still? This was the retrieval bottleneck."""
    print("\n  strength 读取（回归检查）")
    d = _fresh("st")
    _seed(200)
    strength.invalidate()
    out = _bench("strength.score x1000",
                 lambda: [strength.score("D-%04d" % i) for i in range(1000)],
                 warm=2, n=10)
    shutil.rmtree(d, ignore_errors=True)
    print("  (修复前单次 search 就触发 4000 次文件读取)")
    return out


def main():
    print("=" * 70)
    print(" 性能基线")
    print("=" * 70)

    try:
        ops = bench_operations()
        bench_write_cold_vs_warm()
        bench_scaling()
        bench_rebuild_calls()
        bench_strength_cost()
    finally:
        shutil.rmtree(SCRATCH, ignore_errors=True)
        m.set_session(None)
        hintmod.set_session(None)
        strength.invalidate()

    print("\n" + "=" * 70)
    print(" 对照点")
    print("=" * 70)
    print(" 2026-12-06 代码修复：")
    print("   search              10.01 -> 2.76 ms   (strength 缓存)")
    print("   build_scoped_chunks 11.85 -> 3.94 ms   (同上)")
    print("   write 的重建次数        2 -> 1         (去掉重复)")
    print()
    print(" 2026-12-06 环境修复（把 data 目录加入 Defender 排除）：")
    print("   写入（稳定文件）     28.4 -> 4.7 ms    (-84%)")
    print("   写入（新目录前50条） 16.9 -> 1.8 ms    (-90%)")
    print("   写入（N=500）        33.4 -> 8.6 ms")
    print()
    print(" 环境修复前后的对照证明了那个判断：profile 显示 _io.open 占写入")
    print(" 时间的 64%、平均 9.3 ms/次，而裸测同一文件只需 0.05 ms。")
    print(" 那不是代码能修的东西——安全软件在扫描每一次文件创建。")
    print(" 排除后写入降到 4.7 ms，其中约 4 ms 是可解释的代码开销")
    print(" (load 0.55 + 写盘 2.1 + 重建 1.5)。")
    print()
    print(" 改动后重跑本脚本对比。任何一项退化都要能解释。")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
