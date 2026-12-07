# doc_consistency.py - do the documents still match the code?
#
# Written after a manual audit found two constants documented at stale values:
#
#   CHUNK_TOTAL_CAP  documented 320, actual 480 -- and the SAME document already
#                    recorded the change to 480 in another section, so it was
#                    contradicting itself
#   MEM_TOKEN_BUDGET documented 1200, actual 1800
#
# Neither is a logic bug, and neither would ever fail a test. They simply make the
# documentation lie, which is worse than no documentation for anyone reading it to
# decide what the code does.
#
# The check is deliberately narrow: it compares `NAME = value` assertions found in
# docs against the live value imported from the modules. It does not try to
# understand prose. Anything it cannot resolve is reported as SKIP rather than
# silently passing, so a renamed constant shows up instead of vanishing.
import importlib
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for sub in ("memory", "core", "ui"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)

DOCS = os.path.join(ROOT, "docs")

# which modules to look in, in order. A name is resolved from the first module
# that defines it.
SOURCES = ["memory_store", "strength", "hints", "profiles", "windowchrome",
           "steps", "tool_registry", "everything"]


def load_sources():
    mods = {}
    for name in SOURCES:
        try:
            mods[name] = importlib.import_module(name)
        except Exception as e:
            print("  (无法导入 %s: %s)" % (name, e))
    return mods


# ANCHOR = 123.4        -> constant
# ANCHOR=123.4          -> same
# `ANCHOR = 123.4`      -> inside backticks, still caught
ASSERTION = re.compile(
    r"([A-Z][A-Z0-9_]{2,})\s*=\s*(-?\d+(?:\.\d+)?)", re.M)

# lines that are explaining history rather than stating a current value
HISTORY_HINTS = ("从 ", "提到", "改为", "原为", "曾经", "以前的", "旧值")


def resolve(mods, name):
    """Find the live value of a constant. Returns (value, module) or (None, None)."""
    for modname, mod in mods.items():
        if hasattr(mod, name):
            return getattr(mod, name), modname
    return None, None


def check_file(path, mods):
    """Return (ok, skipped, failures) for one document."""
    text = open(path, encoding="utf-8").read()
    lines = text.splitlines()
    base = os.path.basename(path)

    ok = skipped = 0
    failures = []

    for m in ASSERTION.finditer(text):
        name, raw = m.group(1), m.group(2)
        line_no = text[:m.start()].count("\n") + 1
        line = lines[line_no - 1] if line_no <= len(lines) else ""

        actual, modname = resolve(mods, name)
        if actual is None:
            skipped += 1
            continue

        # A line describing a past value is not a claim about the present.
        if any(h in line for h in HISTORY_HINTS):
            skipped += 1
            continue

        try:
            documented = float(raw)
            live = float(actual)
        except (TypeError, ValueError):
            skipped += 1
            continue

        if abs(documented - live) > 1e-9:
            failures.append({
                "file": base, "line": line_no, "name": name,
                "documented": raw, "actual": actual, "module": modname,
            })
        else:
            ok += 1

    return ok, skipped, failures


def check_internal_consistency(path):
    """One document must not assert two different values for the same constant.

    This is what actually happened with CHUNK_TOTAL_CAP: the defining section
    said 320, the change-log section said 480. Both looked authoritative.
    """
    text = open(path, encoding="utf-8").read()
    lines = text.splitlines()
    seen = {}
    for m in ASSERTION.finditer(text):
        name, raw = m.group(1), m.group(2)
        line_no = text[:m.start()].count("\n") + 1
        line = lines[line_no - 1] if line_no <= len(lines) else ""
        if any(h in line for h in HISTORY_HINTS):
            continue
        seen.setdefault(name, []).append((line_no, raw))

    conflicts = []
    for name, hits in seen.items():
        values = {v for _, v in hits}
        if len(values) > 1:
            conflicts.append({"name": name, "hits": hits})
    return conflicts


def main():
    mods = load_sources()
    print("=" * 70)
    print(" 文档与代码一致性")
    print("=" * 70)

    if not mods:
        print("\n  无法导入任何模块，检查失败")
        return 2

    print("\n  已加载: %s" % ", ".join(sorted(mods)))

    total_ok = total_skip = 0
    all_failures = []
    all_conflicts = []

    print("\n  逐文件")
    print("  %-34s %6s %8s %8s" % ("file", "ok", "skip", "conflict"))
    for name in sorted(os.listdir(DOCS)):
        if not name.endswith(".md"):
            continue
        path = os.path.join(DOCS, name)
        ok, skipped, failures = check_file(path, mods)
        conflicts = check_internal_consistency(path)
        total_ok += ok
        total_skip += skipped
        all_failures.extend(failures)
        all_conflicts.extend({"file": name, **c} for c in conflicts)
        flag = "" if not (failures or conflicts) else "  <--"
        print("  %-34s %6d %8d %8d%s" % (name, ok, skipped, len(conflicts), flag))

    if all_failures:
        print("\n  与代码不符：")
        for f in all_failures:
            print("    %s:%d  %s = %s  (代码 %s = %s, 来自 %s)"
                  % (f["file"], f["line"], f["name"], f["documented"],
                     f["name"], f["actual"], f["module"]))

    if all_conflicts:
        print("\n  文档自相矛盾：")
        for c in all_conflicts:
            hits = ", ".join("行%d=%s" % (ln, v) for ln, v in c["hits"])
            print("    %s  %s  (%s)" % (c["file"], c["name"], hits))

    print()
    print("=" * 70)
    print("  核对 %d 处常量，跳过 %d 处（历史叙述或未解析）"
          % (total_ok, total_skip))
    if all_failures or all_conflicts:
        print("  发现 %d 处不一致、%d 处自相矛盾"
              % (len(all_failures), len(all_conflicts)))
        print("=" * 70)
        return 1
    print("  全部一致")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
